"""Top-level shipping dispatcher.

Order-flow code, the Order detail serializer and the payment hook reach a
courier through this module so they never import provider apps directly.
The dispatcher resolves the provider via the DB-backed ``ShippingProvider``
row + the in-memory carrier registry. Prices are
:mod:`shipping.rates`, the store's standing promises :mod:`shipping.policy`
and pickup point addresses :mod:`shipping.pickup_points`.
"""

from __future__ import annotations

import operator
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import reduce
from typing import Any

from django import db
from django.db import transaction
from django.db.models import Case, CharField, Exists, OuterRef, Q, Value, When

from shipping.enum import ParcelOutcome, ShippingKind, VoucherState
from shipping.exceptions import ShippingProviderNotFoundError
from shipping.interfaces import (
    PostalAddress,
    ShippingCarrierInterface,
    Voucher,
    get_provider,
    is_registered,
    registered_providers,
)
from shipping.models import ShippingProvider
lazy from order.models.order import Order

# Defensive cap on free-text notes that ride along to the courier
# voucher. Neither ACS_Create_Voucher nor BoxNow ``deliveryRequest``
# documents a hard limit on the notes/description field, but the
# printed ACS voucher's "Παρατηρήσεις" cell is only a few lines
# wide and BoxNow's partner portal renders the description in a
# fixed-height box; sending 2-3 sentences is helpful, sending a
# novel just truncates ugly. 500 chars is comfortable for either
# side.
DELIVERY_NOTES_MAX_LEN = 500


def sanitize_delivery_notes(value: object) -> str:
    """Return courier-safe free-text notes — trimmed, single-spaced, capped.

    Couriers render this field verbatim on the voucher / partner
    portal. Embedded CRs and tabs make the layout shift
    unpredictably (and a stray ``\\r`` can be interpreted as a
    record separator on ACS's side), so we collapse whitespace runs
    to a single space and trim to ``DELIVERY_NOTES_MAX_LEN``.
    Lives here so both ``shipping_acs`` and ``shipping_boxnow``
    payload builders can pull it without cross-app imports.
    """
    if not value:
        return ""
    text = " ".join(str(value).split())
    return text[:DELIVERY_NOTES_MAX_LEN]


#: What a carrier says of a parcel whose voucher was canceled.
CANCELED_OUTCOMES = (ParcelOutcome.NEVER_LEFT, ParcelOutcome.UNCLEAR)

# Between the address line 2 and the customer's note in one notes field.
DELIVERY_NOTES_SEPARATOR = " | "


@dataclass(frozen=True, slots=True)
class CourierNotes:
    """The notes a voucher carries: the floor, the address line 2, then
    the customer's note, within ``DELIVERY_NOTES_MAX_LEN``.

    For a courier whose recipient address field is the street alone (ACS's
    ``Recipient_Address``: "the street without the area or place"), the
    flat or floor rides in the free-text notes. The floor and the address
    line are never cut (both are short: a label, and a field capped well
    under the limit); the customer's note is cut first to make room. Each
    part is sanitised as :func:`sanitize_delivery_notes` does.
    """

    address_line_2: str
    customer_notes: str
    floor: str = ""

    def _parts(self) -> tuple[str, str, str]:
        """The floor, the address line and the customer's note, each as
        :attr:`sent` carries it."""
        floor = sanitize_delivery_notes(self.floor)
        line = sanitize_delivery_notes(self.address_line_2)
        notes = sanitize_delivery_notes(self.customer_notes)
        head = DELIVERY_NOTES_SEPARATOR.join(p for p in (floor, line) if p)
        if head and notes:
            room = (
                DELIVERY_NOTES_MAX_LEN
                - len(head)
                - len(DELIVERY_NOTES_SEPARATOR)
            )
            notes = notes[:room].rstrip() if room > 0 else ""
        return floor, line, notes

    @property
    def sent(self) -> str:
        """The text the courier receives."""
        return DELIVERY_NOTES_SEPARATOR.join(p for p in self._parts() if p)

    @property
    def customer_part(self) -> str:
        """The customer's note as :attr:`sent` carries it: cut to make room
        for the floor and the address line, not cut again on its own."""
        return self._parts()[2]


@dataclass(frozen=True, slots=True)
class LiveVoucher:
    """An order's voucher that nobody canceled, or the request for one."""

    #: The carrier's code, as it records itself on the order
    #: (``Order.shipping_carrier``).
    carrier: str
    shipment: Any
    voucher: Voucher


class ShippingService:
    """Provider-agnostic dispatcher used by the rest of the codebase."""

    # ------------------------------------------------------------------
    # Lookup
    # ------------------------------------------------------------------

    @classmethod
    def adapter_for(cls, provider_code: str):
        """Return the registered carrier adapter for ``provider_code``."""
        return get_provider(provider_code)

    @classmethod
    def adapter_for_order(cls, order: Order):
        """Return the adapter attached to ``order`` or None.

        Falls back to None when the order has no shipping provider FK or
        the provider's adapter is not registered (e.g. its app is
        disabled in this deploy).
        """
        provider = getattr(order, "shipping_provider", None)
        if provider is None or not is_registered(provider.code):
            return None
        return get_provider(provider.code)

    # ------------------------------------------------------------------
    # Create / cancel / labels
    # ------------------------------------------------------------------

    @classmethod
    def create_shipment_for_order(
        cls,
        order: Order,
        *,
        payload: dict[str, Any] | None = None,
    ):
        """Dispatch shipment creation to the order's provider adapter.

        Returns the adapter's shipment row; returns None when the order
        has no provider attached (legacy rows pre-Phase-0 migration).
        """
        adapter = cls.adapter_for_order(order)
        if adapter is None:
            return None
        kind = ShippingKind(order.shipping_kind)
        return adapter.create_shipment(order, kind=kind, payload=payload or {})

    @classmethod
    def create_shipment_row_for_order(
        cls,
        order: Order,
        *,
        payload: dict[str, Any] | None = None,
        items: list[tuple[Any, int]] | None = None,
    ) -> None:
        """Persist the provider's shipment row at order-creation time.

        Idempotent and a no-op when the order has no provider attached
        or the provider's adapter does not implement
        ``create_shipment_row``.

        Used by the two ``CheckoutService.create_order_from_cart*`` paths so
        each path collapses from a per-provider if/elif tower into one
        registry-dispatched call.
        """
        adapter = cls.adapter_for_order(order)
        if adapter is None:
            return
        kind = ShippingKind(order.shipping_kind)
        adapter.create_shipment_row(
            order, kind=kind, payload=payload or {}, items=items
        )

    @classmethod
    def follow_pay_way(cls, order: Order) -> None:
        """Make the vouchers still to be requested for *order* collect what
        its pay way says now (:meth:`ShippingCarrierInterface.follow_pay_way`).
        The caller holds the order and its shipments locked
        (``shipping.locks.lock_order_and_shipments``)."""
        for adapter, shipment in cls._stored_shipments(order):
            if not adapter.has_live_voucher(shipment):
                adapter.follow_pay_way(shipment, order)

    @classmethod
    def dispatch_create_shipment_task(cls, order: Order) -> None:
        """Fire the provider's create-shipment Celery task.

        The order MUST have ``shipping_provider`` set — orders created
        through either of the ``CheckoutService.create_order_from_cart*``
        paths always go through ``CheckoutOrderFields._assign_shipping_provider``, which
        sets it from the quote. A missing provider here means the order is genuinely
        provider-less (e.g. flat-rate home delivery without a courier
        adapter) — silently return.

        Defers the per-carrier dispatch with ``transaction.on_commit``
        so the Celery worker never receives the order_id before the
        creating transaction has committed. Without this guard the
        worker observed a "Order N not found" race (verified on prod
        order 47, 2026-04-30): the task fired inside the open
        ``create_order_from_cart`` transaction, the worker
        looked up the order on a different DB connection, and gave up
        permanently because Order.DoesNotExist isn't a retryable
        exception. ``on_commit`` is a no-op outside a transaction, so
        the admin "issue voucher now" action and other already-
        committed call sites still dispatch immediately.
        """

        adapter = cls.adapter_for_order(order)
        if adapter is None:
            return
        # Capture the tenant schema NOW: on_commit fires after the
        # request's schema context can unwind (Stripe replay / manual
        # reprocess), where the carrier task would otherwise dispatch
        # under public and permanently fail on Order.DoesNotExist.
        schema = db.connection.schema_name
        transaction.on_commit(
            lambda: adapter.dispatch_create_shipment_task(
                order, schema_name=schema
            )
        )

    @classmethod
    def cancel_shipment(cls, order: Order, *, reason: str = "") -> bool:
        """Cancel the order's shipment. Returns True when dispatched."""
        adapter = cls.adapter_for_order(order)
        if adapter is None:
            return False
        shipment = adapter.shipment_for_order(order)
        if shipment is None:
            return False
        adapter.cancel_shipment(shipment, reason=reason)
        return True

    @classmethod
    def can_cancel_shipment(cls, order: Order) -> bool:
        """Whether the order's carrier would still accept a cancel.

        Local data only, no carrier call; True when the order has no
        shipment. See :meth:`ShippingCarrierInterface.can_cancel_shipment`.
        """
        adapter = cls.adapter_for_order(order)
        if adapter is None:
            return True
        shipment = adapter.shipment_for_order(order)
        if shipment is None:
            return True
        return adapter.can_cancel_shipment(shipment)

    @classmethod
    def canceled_shipment_q(cls) -> Q | None:
        """Orders a carrier left open behind a canceled shipment, as a
        ``Q`` on ``Order``: every carrier's answer
        (:meth:`ShippingCarrierInterface.canceled_shipment_q`) OR-ed, or
        ``None`` when no carrier leaves one."""
        rules = [
            rule
            for adapter in registered_providers()
            if (rule := adapter.canceled_shipment_q()) is not None
        ]
        return reduce(operator.or_, rules) if rules else None

    @classmethod
    def moves_by_carrier(cls, order: Order) -> bool:
        """Whether a carrier takes the order's parcel: its provider keeps a
        shipment of its own (a voucher, a locker parcel). The merchant's
        own ``flat_rate`` delivery keeps none."""
        adapter = cls.adapter_for_order(order)
        return (
            adapter is not None
            and adapter.shipment_for_order(order) is not None
        )

    @classmethod
    def carrier_holds_the_parcel(
        cls, order: Order, *, loaded: bool = False
    ) -> bool:
        """The order's carrier has issued a voucher nobody canceled.
        Only a query that joined the shipments can trust the loaded row.
        A carrier may have updated a cached shipment since checkout."""
        stored = cls._shipment(order, loaded=loaded)
        if stored is None:
            return False
        adapter, shipment = stored
        voucher = adapter.voucher(shipment)
        return voucher is not None and voucher.state is VoucherState.ISSUED

    @classmethod
    def _own_parcels(cls) -> list[tuple[ShippingCarrierInterface, Q]]:
        """Each carrier, and the orders whose own parcel it holds, as a ``Q``
        on ``Order``: the parcel the order's receipt declares the movement of.

        That is the parcel of the carrier the order's provider names: the
        receipt is built from its shipment (:meth:`delivery_address`), and
        the provider stays while any carrier has a live voucher
        (``order.edit_rules``), so a parcel sent beside it changes nothing. A
        parcel of another carrier is the order's own when it is the only one,
        and a canceled one only while no other stands: staff may have sent the
        goods with another carrier since. An order has one, or none."""
        none = Q(pk__in=[])
        standing: dict[str, Q] = {}
        canceled: dict[str, Q] = {}
        for adapter in registered_providers():
            if (held := adapter.holds_the_parcel_q()) is None:
                continue
            gone = adapter.parcel_outcome_q(CANCELED_OUTCOMES) or none
            standing[adapter.code] = held & ~gone
            canceled[adapter.code] = held & gone

        def own(code: str, among: dict[str, Q]) -> Q:
            others = [q for other, q in among.items() if other != code]
            its_provider = Exists(
                ShippingProvider.objects.filter(
                    pk=OuterRef("shipping_provider"), code=code
                )
            )
            return among[code] & (
                Q(its_provider) | ~reduce(operator.or_, others, none)
            )

        any_stands = reduce(operator.or_, standing.values(), none)
        return [
            (
                get_provider(code),
                own(code, standing) | (own(code, canceled) & ~any_stands),
            )
            for code in standing
        ]

    @classmethod
    def _own_parcel_q(
        cls, rule_of: Callable[[ShippingCarrierInterface], Q | None]
    ) -> Q:
        """Orders whose own parcel (:meth:`_own_parcels`) is as its carrier's
        rule says; none of a carrier with no rule."""
        return reduce(
            operator.or_,
            [
                its_own & rule
                for adapter, its_own in cls._own_parcels()
                if (rule := rule_of(adapter)) is not None
            ],
            Q(pk__in=[]),
        )

    @classmethod
    def parcel_outcome(cls, order: Order) -> ParcelOutcome | None:
        """How its carrier says the order's own parcel ended, or ``None``
        while it has not said: :meth:`parcel_outcome_q` for one order, as
        stored."""
        outcome = (
            type(order)
            .objects.filter(pk=order.pk)
            .values_list(cls.outcome_case(cls.parcel_outcome_q), flat=True)
            .get()
        )
        return None if outcome is None else ParcelOutcome(outcome)

    @staticmethod
    def outcome_case(rule_of: Callable[[ParcelOutcome], Q]) -> Case:
        """The outcome whose rule an ``Order`` meets, by its value, for a
        query; NULL when it meets none."""
        return Case(
            *(
                When(rule_of(each), then=Value(each.value))
                for each in ParcelOutcome
            ),
            default=None,
            output_field=CharField(),
        )

    @classmethod
    def delivered_parcels(cls, order: Order) -> list[tuple[str, str]]:
        """The parcels of *order* their carrier reports delivered: the
        carrier's name, as the store shows it, and the number."""
        found = [
            (adapter.code, adapter.shipment_number(shipment))
            for adapter, shipment in cls._stored_shipments(order)
            if adapter.parcel_outcome(shipment) is ParcelOutcome.DELIVERED
        ]
        names = dict(
            ShippingProvider.objects.filter(
                code__in=[code for code, _number in found]
            ).values_list("code", "name")
        )
        return [(names[code], number) for code, number in found]

    @classmethod
    def parcel_outcome_q(cls, *outcomes: ParcelOutcome) -> Q:
        """Orders whose own parcel (:meth:`_own_parcels`) ended in one of
        *outcomes*, as a ``Q`` on ``Order``."""
        return cls._own_parcel_q(lambda a: a.parcel_outcome_q(outcomes))

    @classmethod
    def any_parcel_outcome_q(
        cls, *outcomes: ParcelOutcome, under_its_number: bool
    ) -> Q:
        """Orders for which any carrier reports one of *outcomes*, their own
        parcel or not, as a ``Q`` on ``Order``; with *under_its_number* only of
        a parcel that travels under the number the order has."""

        def rule(adapter: ShippingCarrierInterface) -> Q | None:
            ended = adapter.parcel_outcome_q(outcomes)
            if ended is None or not under_its_number:
                return ended
            under = adapter.under_orders_number_q()
            return None if under is None else ended & under

        return cls._any_carrier(rule)

    @classmethod
    def cash_not_paid_out_q(cls, before: datetime) -> Q:
        """Orders whose cash a carrier collected before *before* and has not
        paid out, whichever parcel they follow, as a ``Q`` on ``Order``."""
        return cls._any_carrier(lambda a: a.cash_not_paid_out_q(before))

    @classmethod
    def parcel_returned_q(cls, since: datetime) -> Q:
        """Orders whose own parcel is reported back at the store, its last
        event at *since* or later, as a ``Q`` on ``Order``."""
        return cls._own_parcel_q(lambda a: a.parcel_returned_q(since))

    @classmethod
    def parcel_coming_back_q(cls, first: datetime, last: datetime) -> Q:
        """Orders whose own parcel turned around and is not reported back
        yet, its last event between *first* and *last*, as a ``Q`` on
        ``Order``."""
        return cls._own_parcel_q(lambda a: a.parcel_coming_back_q(first, last))

    @classmethod
    def own_parcel_has_another_number_q(cls) -> Q:
        """Orders whose number is none of their own parcel's, which nobody
        canceled, as a ``Q`` on ``Order``."""
        return cls._own_parcel_q(lambda a: a.holds_another_parcel_q())

    @staticmethod
    def _any_carrier(
        rule_of: Callable[[ShippingCarrierInterface], Q | None],
    ) -> Q:
        rules = [
            rule
            for adapter in registered_providers()
            if (rule := rule_of(adapter)) is not None
        ]
        return reduce(operator.or_, rules, Q(pk__in=[]))

    @staticmethod
    def _loaded_shipments(
        order: Order,
    ) -> list[tuple[ShippingCarrierInterface, Any]]:
        """Every registered carrier's shipment of the order, as the order holds
        it, not only the one its provider names now: a voucher binds the order
        whoever the provider is."""
        return [
            (adapter, shipment)
            for adapter in registered_providers()
            if (shipment := adapter.shipment_for_order(order)) is not None
        ]

    @classmethod
    def _stored_shipments(
        cls, order: Order
    ) -> list[tuple[ShippingCarrierInterface, Any]]:
        """:meth:`_loaded_shipments`, each read again as stored now."""
        return [
            (adapter, type(shipment)._default_manager.get(pk=shipment.pk))
            for adapter, shipment in cls._loaded_shipments(order)
        ]

    @classmethod
    def has_live_voucher(cls, order: Order) -> bool:
        """Whether the order has a courier voucher nobody canceled, or a
        request for one that may have reached the courier
        (:meth:`ShippingCarrierInterface.has_live_voucher`): what locks its
        delivery (``order.edit_rules``). Local data only, no carrier call."""
        return any(
            adapter.has_live_voucher(shipment)
            for adapter, shipment in cls._stored_shipments(order)
        )

    @classmethod
    def live_vouchers(cls, order: Order) -> list[LiveVoucher]:
        """The vouchers behind :meth:`has_live_voucher`, each with its carrier
        and shipment; the issued ones before the requests for another."""
        found = [
            LiveVoucher(adapter.code, shipment, voucher)
            for adapter, shipment in cls._stored_shipments(order)
            if adapter.has_live_voucher(shipment)
            and (voucher := adapter.voucher(shipment)) is not None
        ]
        return sorted(
            found,
            key=lambda each: each.voucher.state is not VoucherState.ISSUED,
        )

    @classmethod
    def holds_another_parcel_q(cls) -> Q:
        """Orders for which a carrier holds a parcel that nobody canceled and
        that does not travel under their number, as a ``Q`` on ``Order``
        (every carrier's
        :meth:`ShippingCarrierInterface.holds_another_parcel_q` OR-ed)."""
        return cls._any_carrier(lambda a: a.holds_another_parcel_q())

    @classmethod
    def awaits_voucher(cls, order: Order) -> bool:
        """Whether the order's carrier is still to be asked for its voucher
        (:meth:`ShippingCarrierInterface.awaits_voucher`)."""
        stored = cls._shipment(order, loaded=False)
        if stored is None:
            return False
        adapter, shipment = stored
        return adapter.awaits_voucher(shipment)

    @classmethod
    def is_canceled_number(
        cls, order: Order, number: str, courier: str
    ) -> bool:
        """Whether *number* of *courier* (as ``Order.shipping_carrier`` names
        it) is of a voucher of the order that was canceled: no parcel travels
        under it. Not one that is live now, which a carrier may issue again or
        staff adopt after a cancel, nor the same number of another courier."""
        return cls._is_canceled_among(
            cls._stored_shipments(order), number, courier
        )

    @classmethod
    def canceled_number_q(cls) -> Q:
        """:meth:`is_canceled_number` of the number and the courier an order
        holds, as a ``Q`` on ``Order`` (every carrier's
        :meth:`ShippingCarrierInterface.canceled_number_q` OR-ed)."""

        def rule_of(adapter: ShippingCarrierInterface) -> Q | None:
            rule = adapter.canceled_number_q()
            if rule is None:
                return None
            return rule & cls._names_carrier_q(adapter)

        return cls._any_carrier(rule_of)

    @classmethod
    def was_loaded_with_a_canceled_number(cls, order: Order) -> bool:
        """:meth:`is_canceled_number` of the number *order* holds, by the
        shipments it was loaded with: for an answer that shows them too."""
        return cls._is_canceled_among(
            cls._loaded_shipments(order),
            order.tracking_number,
            order.shipping_carrier,
        )

    @classmethod
    def _is_canceled_among(
        cls,
        shipments: list[tuple[ShippingCarrierInterface, Any]],
        number: str,
        courier: str,
    ) -> bool:
        return any(
            number in adapter.canceled_numbers(shipment)
            and cls.names_carrier(courier, adapter)
            and not (
                adapter.has_live_voucher(shipment)
                and (voucher := adapter.voucher(shipment)) is not None
                and voucher.number == number
            )
            for adapter, shipment in shipments
        )

    @staticmethod
    def names_carrier(courier: str, adapter: ShippingCarrierInterface) -> bool:
        """Whether *courier* is *adapter*'s: its code, as it records itself,
        or the name the store shows for it, as staff and AI apps write it."""
        name = courier.strip().casefold()
        return name == adapter.code or name in {
            each.casefold()
            for each in ShippingProvider.objects.filter(
                code=adapter.code
            ).values_list("name", flat=True)
        }

    @staticmethod
    def _names_carrier_q(adapter: ShippingCarrierInterface) -> Q:
        """:meth:`names_carrier` of ``Order.shipping_carrier``, as a ``Q`` on
        ``Order``."""
        return Q(shipping_carrier__iexact=adapter.code) | Q(
            Exists(
                ShippingProvider.objects.filter(
                    code=adapter.code, name__iexact=OuterRef("shipping_carrier")
                )
            )
        )

    @staticmethod
    def carrier_of(shipment: Any) -> ShippingCarrierInterface:
        """The registered carrier whose shipment row *shipment* is."""
        for adapter in registered_providers():
            if adapter.shipment_relation is None:
                continue
            owned = Order._meta.get_field(adapter.shipment_relation)
            if owned.related_model is type(shipment):
                return adapter
        raise ShippingProviderNotFoundError(type(shipment).__name__)

    @classmethod
    def parcel_numbers(cls, shipment: Any) -> frozenset[str]:
        """Every number the parcels of one carrier shipment travel under
        (:meth:`ShippingCarrierInterface.parcel_numbers`)."""
        return cls.carrier_of(shipment).parcel_numbers(shipment)

    @classmethod
    def shipment_outcome(cls, shipment: Any) -> ParcelOutcome | None:
        """:meth:`parcel_outcome` of one carrier shipment row."""
        return cls.carrier_of(shipment).parcel_outcome(shipment)

    @classmethod
    def shipment_has_live_voucher(cls, shipment: Any) -> bool:
        """:meth:`has_live_voucher` for one carrier shipment row, as stored:
        the row's own carrier answers."""
        return cls.carrier_of(shipment).has_live_voucher(
            type(shipment)._default_manager.get(pk=shipment.pk)
        )

    @classmethod
    def _shipment(cls, order: Order, *, loaded: bool):
        """The order's carrier adapter and its shipment row, or
        ``None`` when the order has no carrier or shipment.

        Read it again unless the caller joined it. The order may hold a
        row cached before the
        carrier path saved the voucher or parcel on its own (locked)
        copy and then recorded the tracking number on the order."""
        adapter = cls.adapter_for_order(order)
        if adapter is None:
            return None
        shipment = adapter.shipment_for_order(order)
        if shipment is None:
            return None
        if not loaded:
            shipment = type(shipment)._default_manager.get(pk=shipment.pk)
        return adapter, shipment

    @classmethod
    def delivery_address(cls, order: Order) -> PostalAddress | None:
        """Where the order's carrier takes the parcel, or ``None`` when the
        order does not move through a carrier (no provider, or one with no
        shipment of its own, like the merchant's ``flat_rate`` delivery).

        The pickup point's address for a locker or station order
        (:meth:`ShippingCarrierInterface.pickup_point_address`), the
        buyer's shipping address otherwise. Raises ``ValueError`` when the
        pickup point's address is not known.
        """
        adapter = cls.adapter_for_order(order)
        if adapter is None:
            return None
        shipment = adapter.shipment_for_order(order)
        if shipment is None:
            return None
        return adapter.pickup_point_address(shipment) or PostalAddress(
            street=order.street,
            street_number=order.street_number,
            postal_code=order.zipcode,
            city=order.city,
        )

    @classmethod
    def fetch_label_bytes(
        cls, order: Order, *, by_store_staff: bool
    ) -> bytes | None:
        """Return the label PDF for ``order``, or None when it has none.

        None covers every "no label" case: no carrier, no shipment row,
        or a shipment the carrier has not booked yet
        (:meth:`ShippingCarrierInterface.has_label`). The carrier is
        called only for a label that exists.
        """
        adapter = cls.adapter_for_order(order)
        if adapter is None:
            return None
        shipment = adapter.shipment_for_order(order)
        if shipment is None or not adapter.has_label(shipment):
            return None
        return adapter.fetch_label_bytes(
            shipment, by_store_staff=by_store_staff
        )

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------

    @classmethod
    def serialize_shipment(
        cls,
        order: Order,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> dict | None:
        """Return the adapter's detail-serializer dict for ``order``."""
        adapter = cls.adapter_for_order(order)
        if adapter is None:
            return None
        shipment = adapter.shipment_for_order(order)
        if shipment is None:
            return None
        return adapter.serialize_shipment(shipment, context=context or {})

    # ------------------------------------------------------------------
    # Validation (used by order/checkout/service._validate_address_data)
    # ------------------------------------------------------------------

    @classmethod
    def validate_order_payload(
        cls,
        *,
        provider_code: str,
        kind: ShippingKind | str,
        payload: dict[str, Any],
    ) -> dict[str, list[str]]:
        """Delegate validation to the provider adapter (DRF errors-dict)."""
        adapter = cls.adapter_for(provider_code)
        kind_enum = (
            kind if isinstance(kind, ShippingKind) else ShippingKind(kind)
        )
        return adapter.validate_order_payload(kind=kind_enum, payload=payload)
