"""What the store ships, where, and at what price.

The DB-backed ``ShippingRate`` row is the one source of a delivery's price,
availability and weight cap. Checkout's options, its quote and order
creation all pass the gate here (:meth:`ShippingRates.active_rate`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.db.models import Q, QuerySet
from djmoney.money import Money

from pay_way.models import PayWay
from pay_way.services import PayWayService
from shipping.enum import FreeShippingSource, ShippingKind
from shipping.exceptions import (
    ShippingParcelTooLargeError,
    ShippingRegionUnavailableError,
    ShippingUnavailableError,
    ShippingWeightExceededError,
)
from shipping.interfaces import (
    ShippingCarrierInterface,
    get_provider,
    is_registered,
)
from shipping.models import ShippingProvider, ShippingRate
from shipping.zones import carrier_offers, destination_rates, reaching

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ShippingCharge:
    """What a shipping option costs a cart, and what made it free.

    ``waived_by`` is set only when a rule took a real price to 0: the
    rate's own free-shipping threshold, or a free-shipping promotion. A
    rate that simply costs nothing has none.
    """

    price: Money
    waived_by: FreeShippingSource | None = None


class ShippingRates:
    """The offers and prices behind checkout's delivery step."""

    # ------------------------------------------------------------------
    # Available options (for /api/v1/shipping/options)
    # ------------------------------------------------------------------

    @classmethod
    def available_options(
        cls,
        *,
        country_code: str,
        order_value_amount: Decimal | float = 0.0,
        currency: str = "EUR",
        weight_grams: int | None = None,
        items: Iterable[tuple[Any, int]] | None = None,
        region_id: str | None = None,
        free: bool = False,
    ) -> list[dict[str, Any]]:
        """Return the matrix of (provider, kind) options for checkout.

        ``country_code`` is required — a ``ShippingRate`` of a zone of
        the country is what makes a (provider, kind) offerable at all,
        so there is no destination-agnostic matrix to return.

        Filters by:
        * ``ShippingProvider.is_active = True``.
        * Provider must have an adapter registered (so deployments
          missing a provider app don't surface its options).
        * The (provider, kind)'s per-kind feature flag
          (``adapter.is_kind_enabled``).
        * An active ``ShippingRate`` exists for
          (provider, country_code, kind) — the single source of
          "does this store ship this way to this country".

        A cart heavier than the rate's ``max_weight_grams`` still gets
        its row, flagged ``exceeds_max_weight`` — the storefront shows
        it disabled with a reason rather than a step that silently has
        one fewer option. The same goes for ``items`` (the cart's
        ``(product, quantity)`` pairs, when the caller's cart is known)
        that do not fit the carrier's parcels: ``exceeds_parcel_size``,
        decided by the rule :meth:`assert_available` enforces.

        ``region_id`` picks the zone a home delivery is priced by
        (``shipping.zones``): without one, the country's base zone, the
        rows a checkout shows before the shopper picks a region. It and
        ``free`` (a free-shipping promotion) are what :meth:`quote` prices
        with, so a caller that knows them (the checkout quote) gets each
        row at the price an order would be charged, with ``waived_by``
        saying what made it free.
        """
        items = None if items is None else list(items)
        country_code = country_code.upper()
        order_value = Money(order_value_amount, currency)

        options: list[dict[str, Any]] = []
        for provider, kind, adapter, rate in cls.offered_rates(
            country_code, region_id
        ):
            exceeds_max_weight = bool(
                weight_grams is not None
                and rate.max_weight_grams is not None
                and weight_grams > rate.max_weight_grams
            )
            exceeds_parcel_size = False
            compartment_size = None
            if items is not None:
                try:
                    adapter.assert_parcel_fits(kind=kind, items=items)
                except ShippingParcelTooLargeError:
                    exceeds_parcel_size = True
                else:
                    compartment_size = adapter.parcel_size(
                        kind=kind, items=items
                    )
            charge = cls._priced(
                rate,
                country_code=country_code,
                region_id=region_id,
                weight_grams=weight_grams,
                order_value=order_value,
                free=free,
            )

            # Per-(provider, kind) logo: ``pickup_point`` rows
            # prefer ``logo_pickup_point`` when uploaded so a
            # carrier can have a distinct locker illustration vs
            # its home-delivery brand mark (e.g. ACS home
            # delivery vs ACS Smartpoint). The model handles the
            # fallback chain; this view just consumes the
            # resolved URL.
            options.append(
                {
                    "provider_code": provider.code,
                    "provider_name": provider.name,
                    "kind": kind.value,
                    "price": charge.price.amount,
                    "waived_by": charge.waived_by,
                    "currency": str(charge.price.currency),
                    "live_mode": provider.live_mode,
                    "priority": provider.priority,
                    "logo_path": provider.logo_path_for_kind(kind.value),
                    "metadata": provider.metadata or {},
                    "pay_ways": cls._pay_ways_for(
                        provider.code, kind, country_code
                    ),
                    "country_code": country_code,
                    "max_weight_grams": rate.max_weight_grams,
                    "exceeds_max_weight": exceeds_max_weight,
                    "exceeds_parcel_size": exceeds_parcel_size,
                    "compartment_size": compartment_size,
                    "delivery_days_min": rate.delivery_days_min,
                    "delivery_days_max": rate.delivery_days_max,
                    # The row itself, for server-side readers
                    # (``ShippingPolicy.cheapest_delivery``); no serializer declares it.
                    "rate": rate,
                }
            )

        options.sort(key=lambda opt: (opt["priority"], opt["provider_code"]))
        return options

    @classmethod
    def offered_rates(
        cls, country_code: str, region_id: str | None = None
    ) -> Iterator[
        tuple[
            ShippingProvider,
            ShippingKind,
            ShippingCarrierInterface,
            ShippingRate,
        ]
    ]:
        """Every (provider, kind) this store ships to ``country_code``
        (and ``region_id``, for a home delivery).

        The one definition of "the store offers this", shared by
        :meth:`available_options` (checkout) and
        ``ShippingPolicy.shipping_policy`` (the public policy), so the two can never disagree. A
        combination is offered when:

        * its ``ShippingProvider`` is active and supports the kind;
        * the provider has an adapter registered (so deployments
          missing a provider app don't surface its options);
        * the adapter's per-kind gate (``is_kind_enabled``) lets it
          through — a provider can advertise capability via the
          ``ShippingProvider`` row but gate user-facing visibility on
          state it controls itself (ACS lockers need synced stations);
        * an active ``ShippingRate`` exists for (provider, kind) in the
          zone the destination resolves to (``shipping.zones.
          destination_rates``) — the single source of "does this store
          ship this way there".
        """
        rates = {
            (rate.provider_id, rate.kind): rate
            for rate in destination_rates(country_code, region_id)
            .filter(is_active=True)
            .select_related("provider")
        }
        qs = (
            ShippingProvider.objects.filter(is_active=True)
            .filter(
                Q(supports_home_delivery=True) | Q(supports_pickup_point=True)
            )
            .order_by("priority", "code")
        )

        for provider in qs:
            if not is_registered(provider.code):
                logger.warning(
                    "Active ShippingProvider '%s' has no registered adapter "
                    "— skipping in offered_rates()",
                    provider.code,
                )
                continue

            adapter = get_provider(provider.code)

            for kind, supported in (
                (ShippingKind.HOME_DELIVERY, provider.supports_home_delivery),
                (ShippingKind.PICKUP_POINT, provider.supports_pickup_point),
            ):
                if not supported:
                    continue
                if not adapter.is_kind_enabled(kind, country_code=country_code):
                    continue

                rate = rates.get((provider.pk, kind.value))
                if rate is None:
                    # No rate for this destination — this (provider,
                    # kind) simply does not ship here.
                    continue

                yield provider, kind, adapter, rate

    @staticmethod
    def eligible_pay_ways(
        provider_code: str,
        kind: ShippingKind,
        country_code: str | None = None,
    ) -> QuerySet[PayWay]:
        """The ways to pay a (provider, kind) delivery can settle, in the
        order of the pay-way list: active, through a provider the store can
        charge with (``PayWayService.shopper_facing``), and by the carrier's
        rules (``filter_by_carrier``)."""
        return PayWayService.filter_by_carrier(
            PayWayService.shopper_facing(PayWay.objects.all()),
            provider_code=provider_code,
            shipping_kind=kind.value,
            country_code=country_code,
        ).order_by("sort_order", "id")

    @staticmethod
    def _pay_ways_for(
        provider_code: str,
        kind: ShippingKind,
        country_code: str | None = None,
    ) -> list[dict]:
        """Payment methods this (provider, kind) can actually settle.

        Runs the pay-way rules rather than restating them: the same
        ``PayWayService.filter_by_carrier`` the checkout calls, so the
        delivery step can never advertise a method the payment step
        would then refuse. Duplicating the logic here is how the two
        drift.

        One small query per option (the table holds a handful of rows
        and both layers are indexed). Deliberately not hoisted into a
        single pass: the exclusions are per (provider, kind) and the
        carrier hook is a queryset filter, so there is no shared
        result to reuse — and a hand-rolled bulk version would be a
        second implementation of the rules.

        Failure is contained. This is advertising copy on a delivery
        card; if it raises, the shopper still gets every shipping
        option and the payment step still filters correctly.
        """

        try:
            return [
                {
                    "id": pay_way.pk,
                    # The KEY, not a label — see the serializer.
                    "key": pay_way.key,
                }
                for pay_way in ShippingRates.eligible_pay_ways(
                    provider_code, kind, country_code
                )
            ]
        except Exception:
            logger.exception(
                "Could not resolve pay ways for shipping option %s/%s — "
                "the delivery card will advertise none",
                provider_code,
                kind.value,
            )
            return []

    # ------------------------------------------------------------------
    # Rate resolution + pricing
    # ------------------------------------------------------------------

    @classmethod
    def resolve_home_delivery_provider(
        cls,
        country_code: str | None,
        weight_grams: int | None = None,
        region_id: str | None = None,
    ) -> str | None:
        """Return the active home-delivery carrier's code for ``country_code``.

        Only a carrier the quote's gate takes there is a candidate
        (:func:`~shipping.zones.carrier_offers`). Lower
        ``ShippingProvider.priority`` wins the tie. Without a
        country, falls back to the lowest-priority active home-delivery
        provider regardless of rate coverage (there is nothing more
        specific to prefer yet). Moved from ``CheckoutService.
        _resolve_active_home_delivery_code`` so both the FK-assignment
        and the pricing paths route ``home_delivery`` through the same
        carrier for the same country — otherwise an order could be
        priced against one carrier's rate and assigned to another.

        With ``weight_grams`` it prefers a carrier whose rate can carry
        that cart, so a capped carrier listed first does not hide an
        uncapped one behind it. When none can, it still names the
        first carrier, so the quote fails as over-weight rather than as
        unavailable for the country.

        With ``region_id`` the carrier is one whose rate is in the zone
        the region resolves to (``shipping.zones``). When none is, while
        one delivers home elsewhere in the country, it names that one, so
        the quote fails as not reaching the region
        (``ShippingRegionUnavailableError``) rather than as unavailable
        for the country.
        """
        carriers = ShippingProvider.objects.filter(
            is_active=True, supports_home_delivery=True
        )
        if not country_code:
            picked = carriers.order_by("priority", "code").first()
            return picked.code if picked is not None else None
        country_code = country_code.upper()
        # Only a carrier the quote's gate takes in the country
        # (``carrier_offers``, as in :meth:`active_rate`): one ahead in
        # priority that checkout refuses (ACS without the store's
        # credentials) would otherwise be named, and the quote fail.
        carriers = carriers.filter(
            pk__in=[
                carrier.pk
                for carrier in carriers
                if carrier_offers(
                    carrier, ShippingKind.HOME_DELIVERY, country_code
                )
            ]
        )
        code = cls._home_delivery_carrier(
            carriers, destination_rates(country_code, region_id), weight_grams
        )
        if code is None and region_id:
            code = cls._home_delivery_carrier(
                carriers,
                reaching(
                    ShippingRate.objects.filter(zone__country_id=country_code)
                ),
                weight_grams,
            )
        return code

    @staticmethod
    def _home_delivery_carrier(
        carriers: QuerySet[ShippingProvider],
        rates: QuerySet[ShippingRate],
        weight_grams: int | None,
    ) -> str | None:
        """The first of ``carriers`` with an active home-delivery rate
        among ``rates``, preferring one whose rate carries
        ``weight_grams`` (:meth:`resolve_home_delivery_provider`)."""
        rate = Q(
            rates__in=rates,
            rates__kind=ShippingKind.HOME_DELIVERY.value,
            rates__is_active=True,
        )
        if weight_grams is not None:
            # In the same filter() as ``rate``, so both conditions hold
            # on ONE rate row, not on two different ones.
            fitting = carriers.filter(
                rate
                & (
                    Q(rates__max_weight_grams__isnull=True)
                    | Q(rates__max_weight_grams__gte=weight_grams)
                )
            )
            picked = fitting.order_by("priority", "code").first()
            if picked is not None:
                return picked.code
        picked = carriers.filter(rate).order_by("priority", "code").first()
        return picked.code if picked is not None else None

    @staticmethod
    def active_provider(code: str) -> ShippingProvider | None:
        """Return the active ``ShippingProvider`` row for *code*, or ``None``."""
        return ShippingProvider.objects.filter(
            code=code, is_active=True
        ).first()

    @classmethod
    def active_rate(
        cls,
        *,
        provider_code: str | None,
        kind: str | None,
        country_code: str | None,
        region_id: str | None = None,
    ) -> ShippingRate:
        """Resolve the single active ``ShippingRate`` for this combination.

        The one gate every quote and every order-creation path shares:
        an active provider, a registered adapter, the provider actually
        supporting ``kind``, the kind enabled for checkout, and an
        active rate in the zone ``(country_code, region_id)`` resolves
        to (``shipping.zones``). A carrier that has the rate elsewhere in
        the country but not in that zone raises
        :class:`~shipping.exceptions.ShippingRegionUnavailableError`.
        Raises
        :class:`~shipping.exceptions.ShippingUnavailableError` the
        moment any of those is not true, naming exactly which — a
        missing ``kind`` included, since ``home_delivery`` auto-
        resolution can still leave it unset when the caller never
        supplied one.
        """
        if not provider_code or not kind or not country_code:
            raise ShippingUnavailableError(
                provider_code=provider_code,
                kind=kind or "",
                country_code=country_code,
            )
        country_code = country_code.upper()
        provider = cls.active_provider(provider_code)
        if provider is None or not carrier_offers(provider, kind, country_code):
            raise ShippingUnavailableError(
                provider_code=provider_code,
                kind=kind,
                country_code=country_code,
            )

        rate = (
            destination_rates(country_code, region_id)
            .select_related("provider")
            .filter(provider=provider, kind=kind, is_active=True)
            .first()
        )
        if rate is not None:
            return rate
        if (
            region_id
            and reaching(
                ShippingRate.objects.filter(
                    provider=provider,
                    kind=kind,
                    zone__country_id=country_code,
                    is_active=True,
                )
            ).exists()
        ):
            # The carrier delivers this way in the country, only not to
            # the region: its zone has no such rate.
            raise ShippingRegionUnavailableError(
                provider_code=provider_code,
                kind=kind,
                country_code=country_code,
                region_code=region_id,
            )
        raise ShippingUnavailableError(
            provider_code=provider_code,
            kind=kind,
            country_code=country_code,
        )

    @staticmethod
    def assert_pickup_point_fits(
        provider_code: str,
        location: Mapping[str, str],
        *,
        items: Iterable[tuple[Any, int]],
    ) -> None:
        """Raise ``PickupPointUnfit`` when the carrier's pickup point
        *location* names cannot take ``items``
        (``ShippingCarrierInterface.assert_pickup_point_fits``)."""
        get_provider(provider_code).assert_pickup_point_fits(
            location, items=items
        )

    @classmethod
    def assert_available(
        cls,
        *,
        provider_code: str | None,
        kind: str | None,
        country_code: str | None,
        region_id: str | None = None,
        weight_grams: int | None = None,
        items: Iterable[tuple[Any, int]] | None = None,
    ) -> ShippingRate:
        """:meth:`active_rate`, plus the weight-cap and parcel-size checks.

        ``items`` are the cart's ``(product, quantity)`` pairs; the
        carrier adapter decides whether they fit its parcels
        (``ShippingCarrierInterface.assert_parcel_fits``). ``None``
        skips that check.

        Used directly (not through :meth:`quote`) by callers that need
        to gate on availability without needing a priced amount — e.g.
        a free-shipping promotion still must not let an unavailable or
        over-weight option through just because it charges nothing.
        """
        rate = cls.active_rate(
            provider_code=provider_code,
            kind=kind,
            country_code=country_code,
            region_id=region_id,
        )
        if (
            weight_grams is not None
            and rate.max_weight_grams is not None
            and weight_grams > rate.max_weight_grams
        ):
            raise ShippingWeightExceededError(
                weight_grams=weight_grams,
                max_weight_grams=rate.max_weight_grams,
            )
        if items is not None:
            get_provider(rate.provider.code).assert_parcel_fits(
                kind=ShippingKind(rate.kind), items=items
            )
        return rate

    @classmethod
    def _priced(
        cls,
        rate: ShippingRate,
        *,
        country_code: str,
        region_id: str | None,
        weight_grams: int | None,
        order_value: Money,
        free: bool = False,
        cached_only: bool = False,
    ) -> ShippingCharge:
        """Price ``rate`` for ``order_value`` — promotion, then threshold, then live quote, then rate price.

        ``free`` is a free-shipping promotion: it waives every rate.
        ``waived_by`` is set only for a rate that has a price to waive: a
        delivery that costs nothing anyway was not made free by anything.

        ``cached_only`` keeps the carrier from being asked (see
        ``ShippingCarrierInterface.live_quote``).

        Deliberately does not re-check availability or the weight cap
        (:meth:`assert_available` already did, or the caller is
        display-only and wants a price regardless — see
        ``available_options``, which shows an over-cap option's price
        alongside its ``exceeds_max_weight`` flag rather than hiding it).
        """
        waiver = None
        if free:
            waiver = FreeShippingSource.PROMOTION
        elif (
            rate.free_shipping_threshold is not None
            and order_value.amount >= rate.free_shipping_threshold.amount
        ):
            waiver = FreeShippingSource.THRESHOLD
        if waiver is not None:
            return ShippingCharge(
                Money(0, order_value.currency),
                waiver if rate.price.amount > 0 else None,
            )

        adapter = get_provider(rate.provider.code)
        live = adapter.live_quote(
            rate=rate,
            country_code=country_code,
            region_id=region_id,
            weight_grams=weight_grams,
            currency=str(order_value.currency),
            cached_only=cached_only,
        )
        if live is not None:
            return ShippingCharge(Money(live, order_value.currency))
        return ShippingCharge(Money(rate.price.amount, order_value.currency))

    @classmethod
    def resolve_live_price(
        cls,
        *,
        provider_code: str | None,
        kind: str | None,
        country_code: str | None,
        region_id: str | None = None,
        weight_grams: int | None = None,
    ) -> None:
        """Have the carrier's live price for this delivery resolved and
        cached, so a later ``quote(cached_only=True)`` finds it.

        Order creation calls it before it takes its locks: a carrier call
        can take seconds, and nothing may wait on a carrier while rows
        are locked. Whatever the answer (a price, or none: the stored
        rate is charged), the carrier's adapter remembers it. A delivery
        the store does not offer has nothing to resolve; the quote
        refuses it.
        """
        try:
            rate = cls.active_rate(
                provider_code=provider_code,
                kind=kind,
                country_code=country_code,
                region_id=region_id,
            )
        except ShippingUnavailableError:
            return
        get_provider(rate.provider.code).live_quote(
            rate=rate,
            country_code=(country_code or "").upper(),
            region_id=region_id,
            weight_grams=weight_grams,
            currency=str(rate.price.currency),
        )

    @classmethod
    def quote(
        cls,
        *,
        provider_code: str | None,
        kind: str | None,
        country_code: str | None,
        region_id: str | None = None,
        weight_grams: int | None = None,
        items: Iterable[tuple[Any, int]] | None = None,
        order_value: Money,
        free: bool = False,
        cached_only: bool = False,
    ) -> ShippingCharge:
        """Gate on availability, weight cap and parcel size, then price.

        ``cached_only`` is for a caller holding row locks: no carrier is
        asked (``ShippingLivePriceUnresolvedError`` when a live price is
        needed and was not resolved first, :meth:`resolve_live_price`).

        The single entry point ``ShippingQuote.shipping_cost`` uses —
        replaces the old ``calculate_shipping_cost`` dispatcher.
        ``free`` is a free-shipping promotion: the price is 0, but the
        gate still runs, so a promotion never makes an unavailable or
        over-weight option orderable. Raises
        :class:`~shipping.exceptions.ShippingUnavailableError` /
        :class:`~shipping.exceptions.ShippingWeightExceededError`
        instead of silently falling back to a generic flat rate:
        ``ShippingRate`` is now the only source of a shipping price, so
        "no rate" is a genuine error state, not a gap to paper over.
        """
        rate = cls.assert_available(
            provider_code=provider_code,
            kind=kind,
            country_code=country_code,
            region_id=region_id,
            weight_grams=weight_grams,
            items=items,
        )
        charge = cls._priced(
            rate,
            country_code=(country_code or "").upper(),
            region_id=region_id,
            weight_grams=weight_grams,
            order_value=order_value,
            free=free,
            cached_only=cached_only,
        )
        price = charge.price
        # Anchor log for the per-carrier pricing decision. Used by ops
        # to answer "did the free-shipping threshold fire for this
        # cart?" without re-running the carrier adapter under a
        # debugger.
        logger.info(
            "Shipping quote: provider=%s kind=%s country=%s "
            "order_value=%.2f %s weight_grams=%s -> %.2f %s",
            provider_code,
            kind,
            country_code,
            order_value.amount,
            order_value.currency,
            weight_grams,
            price.amount,
            price.currency,
            extra={
                "shipping_provider_code": provider_code,
                "shipping_kind": kind,
                "country_code": country_code,
                "region_id": region_id,
                "order_value_amount": str(order_value.amount),
                "currency": str(order_value.currency),
                "weight_grams": weight_grams,
                "shipping_amount": str(price.amount),
                "is_free": price.amount == 0,
            },
        )
        return charge
