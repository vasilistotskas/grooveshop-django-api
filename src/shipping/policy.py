"""What the store promises before a checkout: where it ships, from how
much, and when it is free.

Priced by the rates checkout uses (:class:`~shipping.rates.ShippingRates`),
so an advertised figure and a charged one cannot disagree.
"""

from __future__ import annotations

import logging
import operator
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import reduce
from typing import Any

from django.conf import settings
from django.utils import timezone
from djmoney.money import Money

from country.models import Country
from order.checkout.pay_way_quote import PayWayQuote
from order.checkout.quote import OrderQuoteService
from order.checkout.quote_types import ShippingChoice, threshold_value
from order.checkout.shipping_quote import ShippingQuote
from order.payments.unpaid_orders import ReplaceableOrders
from promotion.engine.benefits import gift_pairs
from promotion.engine.evaluation import PromotionEngine
from shipping.delivery import store_estimated_delivery
from shipping.enum import ShippingKind
from shipping.exceptions import ShippingParcelTooLargeError
from shipping.interfaces import get_provider, is_registered
from shipping.models import (
    ShippingProvider,
    ShippingRate,
    ShippingZoneRegion,
)
from shipping.rates import ShippingRates
from shipping.utils import compute_total_weight_grams
from shipping.zones import (
    chargeable,
    destination_rates,
    offered,
    standing_destinations,
)
lazy from cart.models import Cart
lazy from product.models.product import Product

logger = logging.getLogger(__name__)


def threshold_of(rate: ShippingRate) -> Money:
    """The threshold of a rate ``free_threshold_rates`` returned."""
    threshold = rate.free_shipping_threshold
    assert threshold is not None
    return threshold


@dataclass(frozen=True, slots=True)
class CheapestDelivery:
    """The delivery :meth:`ShippingPolicy.cheapest_delivery` picked:
    its ``price`` and the ``rate`` it is priced by."""

    price: Money
    rate: ShippingRate


@dataclass(frozen=True, slots=True)
class ProductShippingEstimate:
    """What shipping one product on its own costs, at the cheapest.

    ``price`` is the cheapest delivery checkout would charge a cart
    holding that product alone, to ``country_code``; ``free_shipping_
    threshold`` the lowest products subtotal from which a carrier that
    can take it ships free, ``None`` when none ever does.

    ``estimated_delivery`` is that delivery's latest expected day for a
    parcel sent now, and ``estimated_delivery_valid_until`` the moment it
    stops holding (``shipping.delivery.DeliveryEstimate``); both ``None``
    when its rate states no days or the stored cutoff is unreadable.
    """

    country_code: str
    price: Money
    free_shipping_threshold: Decimal | None
    estimated_delivery: date | None
    estimated_delivery_valid_until: datetime | None

    @property
    def free(self) -> bool:
        return self.price.amount == 0


@dataclass(frozen=True, slots=True)
class CartShippingEstimate:
    """What shipping a cart costs as it is, at the cheapest.

    ``price`` is the cheapest delivery checkout would charge the cart to
    ``country_code``, the store's first shipping country, before the
    shopper has given an address.
    """

    country_code: str
    price: Money

    @property
    def free(self) -> bool:
        return self.price.amount == 0


class ShippingPolicy:
    """The store's standing shipping promises and estimates."""

    # ------------------------------------------------------------------
    # The cheapest delivery, before there is an address
    # ------------------------------------------------------------------

    @classmethod
    def product_shipping_from(cls, product) -> ProductShippingEstimate | None:
        """The cheapest delivery of ``product`` bought on its own.

        Priced as checkout prices a cart holding one unit of it and
        nothing else (:meth:`cheapest_delivery`), for a shopper not known
        yet, after the automatic promotions such a cart gets
        (``PromotionEngine.evaluate_single_unit``), whose free shipping
        waives every carrier; weighed and sized with the gifts those
        promotions add.

        The delivery date is that cheapest delivery's
        (``shipping.delivery.store_estimated_delivery``), for a parcel
        sent now.

        ``None`` when the store ships nowhere, or no delivery it offers
        to that country can take the product.
        """

        country_code = cls.initial_country_code()
        if country_code is None:
            return None

        promotion = PromotionEngine.evaluate_single_unit(
            product,
            product.final_price,
            user=None,
            email="",
            replaceable=ReplaceableOrders(None),
        )
        items = [(product, 1), *gift_pairs(promotion)]
        order_value = threshold_value(
            product.final_price, promotion.discount_total
        )
        cheapest = cls.cheapest_delivery(
            country_code,
            items=items,
            order_value=order_value,
            free=promotion.free_shipping,
        )
        if cheapest is None:
            return None

        free_rates = cls.free_threshold_rates(
            country_code,
            weight_grams=compute_total_weight_grams(items),
            items=items,
        )
        delivery = store_estimated_delivery(cheapest.rate, timezone.now())
        return ProductShippingEstimate(
            country_code=country_code,
            price=cheapest.price,
            free_shipping_threshold=(
                threshold_of(free_rates[0]).amount if free_rates else None
            ),
            estimated_delivery=None if delivery is None else delivery.date,
            estimated_delivery_valid_until=(
                None if delivery is None else delivery.valid_until
            ),
        )

    @classmethod
    def cart_shipping_from(
        cls, cart: Cart, *, user
    ) -> CartShippingEstimate | None:
        """The cheapest delivery checkout would charge ``cart`` as it is.

        One read of the cart's lines, as checkout's quote takes it
        (:meth:`OrderQuoteService.quote`): the promotions ``user`` gets
        are evaluated over those lines, and the products value every
        "free above X" rule is judged on (:meth:`OrderQuoteService.
        threshold_value`) and the parcel (the lines and the gifts the
        promotions add) come from the same lines, so a quantity changed
        by another request meanwhile cannot mix two carts. A
        free-shipping promotion waives every carrier. Priced by
        :meth:`cheapest_delivery`, for a shopper whose address is not
        known yet.

        ``None`` when the cart is empty, the store ships nowhere, or no
        delivery it offers to that country can take the cart.
        """

        country_code = cls.initial_country_code()
        if country_code is None:
            return None
        items = tuple(cart.get_items())
        if not items:
            return None

        promotion = PromotionEngine.evaluate(cart, user=user, items=items)
        lines = OrderQuoteService.priced_lines(items, promotion)
        order_value = threshold_value(
            OrderQuoteService.items_subtotal(lines), promotion.discount_total
        )
        parcel_items, _weight_grams = ShippingQuote.parcel(lines, promotion)
        cheapest = cls.cheapest_delivery(
            country_code,
            items=list(parcel_items),
            order_value=order_value,
            free=promotion.free_shipping,
        )
        if cheapest is None:
            return None
        return CartShippingEstimate(
            country_code=country_code, price=cheapest.price
        )

    @classmethod
    def cheapest_delivery(
        cls,
        country_code: str,
        *,
        items: list[tuple[Product, int]],
        order_value: Money,
        free: bool,
    ) -> CheapestDelivery | None:
        """The cheapest delivery checkout would charge ``items`` to
        ``country_code``, before the shopper has given an address.

        Priced as checkout prices it
        (``ShippingRates.available_options``), at the
        country's standing destinations (``shipping.zones.
        standing_destinations``: the base zone for what it offers, each
        region zone for a home delivery it does not, the cheapest
        winning), at ``order_value``, the products value every "free
        above X" rule is judged on; ``free`` is a free-shipping promotion,
        which waives every carrier. A delivery that cannot carry the
        parcel (``exceeds_max_weight`` / ``exceeds_parcel_size``) does
        not count. A carrier priced live is asked as checkout asks it.
        Of deliveries at the same price, the first in the order checkout
        lists them (destination, then provider ``priority`` and code)
        wins, so the rate it answers with is never left to chance.

        ``None`` when no delivery the store offers there can take them.
        """

        weight_grams = compute_total_weight_grams(items)
        options = [
            option
            for destination in standing_destinations([country_code])[
                country_code
            ]
            for option in ShippingRates.available_options(
                country_code=country_code,
                region_id=destination.region_code,
                order_value_amount=order_value.amount,
                currency=str(order_value.currency),
                weight_grams=weight_grams,
                items=items,
                free=free,
            )
            if option["kind"] in destination.kinds
            and not option["exceeds_max_weight"]
            and not option["exceeds_parcel_size"]
        ]
        if not options:
            return None
        # ``min`` keeps the first of equal prices.
        cheapest = min(options, key=operator.itemgetter("price"))
        return CheapestDelivery(
            price=Money(cheapest["price"], order_value.currency),
            rate=cheapest["rate"],
        )

    # ------------------------------------------------------------------
    # The standing policy
    # ------------------------------------------------------------------

    @classmethod
    def shipping_policy(cls) -> list[dict[str, Any]]:
        """The store's standing shipping policy.

        A row per (provider, kind, country) the store actually offers, and
        more where a region differs (below): the offers
        (``ShippingRates.offered_rates``), over :meth:`shippable_country_codes`
        and each country's standing destinations
        (``shipping.zones.standing_destinations``, read for every country
        at once): the base zone, whose rows carry no ``region_codes``, and,
        for a home delivery it does not offer, each region zone that does,
        whose rows name its regions;
        straight from the ``ShippingRate``: no cart, weight or order
        value is involved, so the price is the rate's own, before a
        live carrier quote or a free-shipping threshold.

        A home delivery of the base zone also says where it does not
        reach (``excluded_region_codes``: the regions of a region zone with
        no rate of that carrier), and a region zone that carries less
        than the base zone, or has a carrier the base zone lacks, has a
        row of its own naming its regions. Each row lists the keys of the
        ways to pay an order delivered by it (``pay_way_keys``).

        Powers ``GET /api/v1/shipping/policy`` which the storefront turns into
        its Organization ``hasShippingService`` markup and states before an
        order (art. 8(3) of Directive 2011/83/EU).
        """
        countries = cls.shippable_country_codes()
        standing = standing_destinations(countries)
        zones = cls._region_zones(countries)
        pay_way_keys: dict[tuple[str, ShippingKind, str], list[str]] = {}

        def row(
            country_code: str,
            provider: ShippingProvider,
            kind: ShippingKind,
            rate: ShippingRate,
            *,
            region_codes: Iterable[str],
            excluded_region_codes: Iterable[str] = (),
        ) -> dict[str, Any]:
            key = (provider.code, kind, country_code)
            if key not in pay_way_keys:
                pay_way_keys[key] = cls._pay_way_keys(*key)
            return {
                "country_code": country_code,
                "kind": kind.value,
                "provider_code": provider.code,
                "provider_name": provider.name,
                "price": rate.price.amount,
                "currency": str(rate.price.currency),
                "free_shipping_threshold": (
                    None
                    if rate.free_shipping_threshold is None
                    else rate.free_shipping_threshold.amount
                ),
                "delivery_days_min": rate.delivery_days_min,
                "delivery_days_max": rate.delivery_days_max,
                "max_weight_grams": rate.max_weight_grams,
                "region_codes": list(region_codes),
                "excluded_region_codes": list(excluded_region_codes),
                "pay_way_keys": pay_way_keys[key],
            }

        rows: list[dict[str, Any]] = []
        for country_code in countries:
            # The home carriers of each region zone, asked as checkout
            # asks for one of its regions.
            region_offers = [
                (
                    region_codes,
                    {
                        provider.pk: (provider, rate)
                        for provider, kind, _adapter, rate in (
                            ShippingRates.offered_rates(
                                country_code, region_codes[0]
                            )
                        )
                        if kind == ShippingKind.HOME_DELIVERY
                    },
                )
                for region_codes in zones.get(country_code, ())
            ]
            base_home: dict[int, ShippingRate] = {}
            base_offers_home = False
            for destination in standing[country_code]:
                for (
                    provider,
                    kind,
                    _adapter,
                    rate,
                ) in ShippingRates.offered_rates(
                    country_code, destination.region_code
                ):
                    if kind.value not in destination.kinds:
                        continue
                    excluded: list[str] = []
                    if (
                        not destination.region_codes
                        and kind == ShippingKind.HOME_DELIVERY
                    ):
                        base_offers_home = True
                        base_home[provider.pk] = rate
                        excluded = sorted(
                            code
                            for region_codes, offers in region_offers
                            if provider.pk not in offers
                            for code in region_codes
                        )
                    rows.append(
                        row(
                            country_code,
                            provider,
                            kind,
                            rate,
                            region_codes=destination.region_codes,
                            excluded_region_codes=excluded,
                        )
                    )
            if not base_offers_home:
                # The standing destinations are the region zones already.
                continue
            for region_codes, offers in region_offers:
                for pk, (provider, rate) in offers.items():
                    base = base_home.get(pk)
                    if base is None or cls._carries_less(rate, base):
                        rows.append(
                            row(
                                country_code,
                                provider,
                                ShippingKind.HOME_DELIVERY,
                                rate,
                                region_codes=region_codes,
                            )
                        )
        return rows

    @staticmethod
    def _pay_way_keys(
        provider_code: str, kind: ShippingKind, country_code: str
    ) -> list[str]:
        """The keys the checkout offers for this delivery, each once, in the
        payment method list's order: ``PayWayQuote.offered_pay_ways``, the rule
        a quote and order creation accept by. A home delivery names no
        carrier there (the storefront sends none), so a way any home carrier
        excludes is not offered."""
        offered = PayWayQuote.offered_pay_ways(
            ShippingChoice(
                kind=kind.value,
                provider_code=(
                    None
                    if kind == ShippingKind.HOME_DELIVERY
                    else provider_code
                ),
                country_id=country_code,
            )
        ).order_by("sort_order", "id")
        return list(dict.fromkeys(way.key for way in offered))

    @staticmethod
    def _region_zones(
        country_codes: Iterable[str],
    ) -> dict[str, list[tuple[str, ...]]]:
        """The regions of each region zone of ``country_codes``."""
        zones: dict[int, tuple[str, list[str]]] = {}
        for zone_id, country_code, region_code in (
            ShippingZoneRegion.objects.filter(
                zone__country_id__in=country_codes
            )
            .order_by("zone_id", "region_id")
            .values_list("zone_id", "zone__country_id", "region_id")
        ):
            zones.setdefault(zone_id, (country_code, []))[1].append(region_code)
        by_country: dict[str, list[tuple[str, ...]]] = {}
        for country_code, region_codes in zones.values():
            by_country.setdefault(country_code, []).append(tuple(region_codes))
        return by_country

    @staticmethod
    def _carries_less(rate: ShippingRate, base: ShippingRate) -> bool:
        """Whether ``rate`` takes only lighter parcels than ``base``."""
        if rate.max_weight_grams is None:
            return False
        return (
            base.max_weight_grams is None
            or rate.max_weight_grams < base.max_weight_grams
        )

    # ------------------------------------------------------------------
    # Free-shipping advertising
    # ------------------------------------------------------------------

    @classmethod
    def free_shipping_info(
        cls,
        *,
        currency: str | None = None,
        country_code: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate per-(active rate) free-shipping thresholds.

        Powers ``GET /api/v1/shipping/free-shipping-info``, the store's
        standing "Δωρεάν μεταφορικά άνω των X €" promise, which the
        storefront shows where there is no cart to judge (a product
        page, a visitor who has not added anything). How far a CART is
        from free shipping is the cart's own ``free_shipping_progress``
        (``ShippingQuote.free_shipping_progress``), never this: it also
        weighs the free-shipping promotions and what the cart weighs.
        The semantics keep marketing honest:

        * ``min_threshold`` is the earliest cart subtotal at which at
          least one carrier+kind ships free — i.e. the headline number
          we want to advertise; matches the "from X €" mental model.
        * ``max_threshold`` is the subtotal at which **every** active
          carrier+kind ships free — useful for the cart page's "free
          shipping unlocked" copy.
        * ``providers`` carries the per-row breakdown so the checkout
          summary can show carrier-specific badges if we want to in
          the future without another round-trip.

        ``country_code`` defaults to the first :meth:`shippable_country_
        codes` entry — the same rule checkout uses for its initial
        country — so a caller with no address yet still gets a
        meaningful "from X €" line. The response echoes the country it
        actually used in ``country_code``, which is ``None`` only when
        the store ships nowhere at all yet.

        The rows are :meth:`free_threshold_rates`, the rates checkout
        could actually price for free.
        """
        active_currency = currency or settings.DEFAULT_CURRENCY

        resolved_country = (
            country_code or ""
        ).upper() or cls.initial_country_code()
        if resolved_country is None:
            return {
                "providers": [],
                "min_threshold": None,
                "max_threshold": None,
                "currency": active_currency,
                "country_code": None,
            }

        providers: list[dict[str, Any]] = [
            {
                "provider_code": rate.provider.code,
                "provider_name": rate.provider.name,
                "kind": rate.kind,
                "threshold": threshold_of(rate).amount,
                "priority": rate.provider.priority,
            }
            for rate in cls.free_threshold_rates(resolved_country)
        ]

        providers.sort(key=lambda row: (row["priority"], row["provider_code"]))

        thresholds = [row["threshold"] for row in providers]
        return {
            "providers": providers,
            "min_threshold": min(thresholds) if thresholds else None,
            "max_threshold": max(thresholds) if thresholds else None,
            "currency": active_currency,
            "country_code": resolved_country,
        }

    @classmethod
    def free_threshold_rates(
        cls,
        country_code: str,
        *,
        weight_grams: int | None = None,
        items: Iterable[tuple[Any, int]] | None = None,
    ) -> list[ShippingRate]:
        """The rates to ``country_code`` that ship free above a threshold.

        Judged for the country with no region, as every caller here
        knows none: at its standing destinations
        (``shipping.zones.standing_destinations``), the base zone for
        what it offers, each region zone for a home delivery it does not.

        Each passes the gate ``ShippingRates.active_rate`` puts on a quote (an
        active provider with a registered adapter, supporting the kind,
        the kind enabled for the country, an active rate), and has a
        ``free_shipping_threshold``: a missing threshold is NOT "free at
        €0". With ``weight_grams`` / ``items`` (a cart's ``(product,
        quantity)`` pairs) a rate must also carry that cart, by the
        weight cap and parcel rule ``ShippingRates.assert_available`` enforces: a
        carrier that cannot take the parcel cannot ship it free either.
        Sorted by threshold, lowest first.
        """
        country_code = country_code.upper()
        items = None if items is None else list(items)
        standing = reduce(
            operator.or_,
            (
                destination_rates(country_code, destination.region_code).filter(
                    kind__in=destination.kinds
                )
                for destination in standing_destinations([country_code])[
                    country_code
                ]
            ),
            ShippingRate.objects.none(),
        )
        rates = (
            chargeable(standing)
            .filter(free_shipping_threshold__isnull=False)
            .select_related("provider")
        )

        usable: list[ShippingRate] = []
        for rate in rates:
            if not is_registered(rate.provider.code):
                logger.warning(
                    "Active ShippingRate for '%s' has no registered adapter"
                    " — skipping in free_threshold_rates()",
                    rate.provider.code,
                )
                continue
            if not rate.provider.supports(rate.kind):
                continue
            kind = ShippingKind(rate.kind)
            adapter = get_provider(rate.provider.code)
            if not adapter.is_kind_enabled(kind, country_code=country_code):
                continue
            if (
                weight_grams is not None
                and rate.max_weight_grams is not None
                and weight_grams > rate.max_weight_grams
            ):
                continue
            if items is not None:
                try:
                    adapter.assert_parcel_fits(kind=kind, items=items)
                except ShippingParcelTooLargeError:
                    continue
            usable.append(rate)

        usable.sort(key=lambda rate: threshold_of(rate).amount)
        return usable

    # ------------------------------------------------------------------
    # Where the store ships
    # ------------------------------------------------------------------

    @classmethod
    def initial_country_code(cls) -> str | None:
        """The country a caller with no address yet is judged for.

        The first :meth:`shippable_country_codes` entry, the same one
        the storefront's checkout preselects; ``None`` when the store
        ships nowhere yet.
        """
        return next(iter(cls.shippable_country_codes()), None)

    @classmethod
    def shippable_country_codes(cls) -> list[str]:
        """Alpha-2 codes with at least one active rate, by ``Country.sort_order``.

        A rate in any of a country's zones counts, a region zone's too:
        the store ships somewhere in that country. Its carrier must pass
        the gate a quote puts on it (``shipping.zones.offered``): ACS
        without the store's credentials, or its lockers in a country with
        no stations, makes no country shippable. That is one query for
        the rates and one adapter answer per (carrier, kind).

        The ordering matches the countries API's own default (``Country``
        is itself ``ordering = ["sort_order", "pk"]``), so a caller that lists
        shippable countries and one that lists all countries agree on
        which one is "first" — the rule ``free_shipping_info`` and the
        storefront's initial-country pick both rely on.
        """

        rated_codes = {
            rate.zone.country_id for rate in offered(ShippingRate.objects.all())
        }
        return list(
            Country.objects.filter(alpha_2__in=rated_codes)
            .order_by("sort_order", "pk")
            .values_list("alpha_2", flat=True)
        )
