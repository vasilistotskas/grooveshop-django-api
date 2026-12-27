"""BoxNow adapter for the generic shipping abstraction.

Registers under code ``"boxnow"`` at ``ShippingBoxNowConfig.ready()``
time.  All public methods delegate to the BoxNow service classes
(``shipping_boxnow.services``) so behaviour is unchanged from the pre-abstraction code path.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime
from typing import Any, ClassVar

from django.db.models import (
    BooleanField,
    Exists,
    F,
    Func,
    OuterRef,
    Q,
    QuerySet,
    Value,
)
from django.db.models.functions import JSONObject
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money
from rest_framework import serializers

from core.utils.json_paths import drop_paths, pick_paths
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from shipping.demo import ShipmentRow
from shipping.enum import ParcelOutcome, ShippingKind, VoucherState
from shipping.exceptions import ShippingParcelTooLargeError
from shipping.interfaces import (
    AdminPage,
    AdminPages,
    CollectedCash,
    OrderShipmentField,
    PickupPointInAnotherCountry,
    PickupPointSizeUnknown,
    PickupPointTooSmall,
    PickupPointUnknown,
    PostalAddress,
    ShippingCarrierInterface,
    Voucher,
    register_provider,
)
from shipping.utils import compute_total_weight_grams
from shipping_boxnow import catalogue as boxnow_catalogue
from shipping_boxnow import demo as boxnow_demo
from shipping_boxnow import tasks as boxnow_tasks
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.enum.payment_mode import BoxNowPaymentMode
from shipping_boxnow.exceptions import BoxNowUnsupportedSettlementError
from shipping_boxnow.models import (
    BoxNowLocker,
    BoxNowParcelEvent,
    BoxNowShipment,
)
from shipping_boxnow.packing import derive_compartment, resolve_compartment_size
from shipping_boxnow.serializers.shipment import BoxNowShipmentDetailSerializer
from shipping_boxnow.services import common
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.services.claims import BoxNowMintClaims
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from shipping_boxnow.services.labels import BoxNowLabels
from shipping_boxnow.services.lockers import BoxNowLockers
from shipping_boxnow.services.tracking import BoxNowTracking
from tenant import celery as tenant_celery
lazy from shipping_boxnow.admin.inlines import BoxNowShipmentOrderInline

logger = logging.getLogger(__name__)

# How each final state left the goods. EXPIRED (not collected in time) and
# ACCEPTED_FOR_RETURN are parcels still to be brought back: BOX NOW reports
# RETURNED once the store has them. BOX NOW cancels a parcel only while it is
# ``new``, so a canceled one never left the store.
PARCEL_OUTCOME: dict[str, ParcelOutcome] = {
    BoxNowParcelState.DELIVERED: ParcelOutcome.DELIVERED,
    BoxNowParcelState.RETURNED: ParcelOutcome.RETURNED,
    BoxNowParcelState.EXPIRED: ParcelOutcome.NOT_BACK,
    BoxNowParcelState.ACCEPTED_FOR_RETURN: ParcelOutcome.NOT_BACK,
    BoxNowParcelState.MISSING: ParcelOutcome.NOT_BACK,
    BoxNowParcelState.LOST: ParcelOutcome.NOT_BACK,
    BoxNowParcelState.CANCELED: ParcelOutcome.NEVER_LEFT,
}

# The states that say a parcel is not with the store. Whatever scan follows one
# of them, the parcel is still on its way back until BOX NOW says otherwise.
NOT_BACK_STATES = [
    state
    for state, outcome in PARCEL_OUTCOME.items()
    if outcome is ParcelOutcome.NOT_BACK
]

# The jsonpath of whether a shipment's metadata names parcel ``$number`` as
# canceled, by the rule of ``BoxNowCarrier.canceled_numbers``.
CANCELED_PARCEL_IN_METADATA = """$ ? (
    exists(@.previous_parcels[*] ? (@.parcel_id == $number))
    || exists(
        @.minted_after_cancel[*]
        ? (@.parcel_id == $number && exists(@.canceled_at_boxnow))
    )
)"""

# The admin's colour of each parcel state (an Unfold label variant).
SHIPMENT_STATE_VARIANT: dict[str, str] = {
    BoxNowParcelState.PENDING_CREATION: "default",
    BoxNowParcelState.NEW: "info",
    BoxNowParcelState.IN_DEPOT: "info",
    BoxNowParcelState.FINAL_DESTINATION: "info",
    BoxNowParcelState.DELIVERED: "success",
    BoxNowParcelState.RETURNED: "warning",
    BoxNowParcelState.EXPIRED: "warning",
    BoxNowParcelState.CANCELED: "danger",
    BoxNowParcelState.ACCEPTED_FOR_RETURN: "warning",
    BoxNowParcelState.ACCEPTED_TO_LOCKER: "info",
    BoxNowParcelState.MISSING: "danger",
    BoxNowParcelState.LOST: "danger",
}


@register_provider
class BoxNowCarrier(ShippingCarrierInterface):
    code: ClassVar[str] = "boxnow"
    app_label: ClassVar[str | None] = "shipping_boxnow"
    api_urlconf: ClassVar[str | None] = "shipping_boxnow.urls"
    webhook_urlconf: ClassVar[str | None] = "shipping_boxnow.webhook_urls"
    # BoxNow counts no work of its own; a canceled or re-issued parcel
    # moves the follow-up count (``canceled_shipment_q``).
    attention_models: ClassVar[tuple[str, ...]] = (
        "shipping_boxnow.BoxNowShipment",
    )
    shipment_relation: ClassVar[str | None] = "boxnow_shipment"
    order_detail_prefetches: ClassVar[tuple[str, ...]] = ("boxnow_shipment",)
    # Support pastes a 10-digit voucher, a delivery request or a locker
    # ID and finds the order; the changelist filters on the parcel state.
    admin_order_search_fields: ClassVar[tuple[str, ...]] = (
        "boxnow_shipment__parcel_id",
        "boxnow_shipment__delivery_request_id",
        "boxnow_shipment__locker_external_id",
    )
    admin_order_list_filters: ClassVar[tuple[str, ...]] = (
        "boxnow_shipment__parcel_state",
    )

    location_keys: ClassVar[tuple[str, ...]] = ("boxnow_locker_id",)
    tracking_url_template: ClassVar[str | None] = (
        "https://boxnow.gr/en?track={number}"
    )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def create_shipment(
        self,
        order: Order,
        *,
        kind: ShippingKind,
        payload: dict[str, Any] | None = None,
    ) -> BoxNowShipment:
        return BoxNowShipmentCreation.create_shipment_for_order(order)

    def cancel_shipment(self, shipment: Any, *, reason: str = "") -> None:
        BoxNowCancellation.cancel_shipment(shipment, reason=reason)

    def can_cancel_shipment(self, shipment: Any) -> bool:
        return BoxNowCancellation.can_cancel_shipment(shipment)

    def canceled_shipment_q(self) -> Q:
        # A canceled parcel leaves its order as it is
        # (``BoxNowTracking._apply_order_status_transition``).
        return Q(boxnow_shipment__parcel_state=BoxNowParcelState.CANCELED)

    def has_label(self, shipment: Any) -> bool:
        return shipment.standing_number is not None

    def fetch_label_bytes(
        self, shipment: Any, *, by_store_staff: bool
    ) -> bytes:
        return BoxNowLabels.fetch_label_bytes(shipment)

    def fetch_tracking_events(self, shipment: Any) -> list[dict[str, Any]]:
        # BoxNow is webhook-driven — events arrive via the webhook
        # receiver, not by polling. No-op here.
        return []

    def shipment_state(self, shipment: Any) -> tuple[str, StrOrPromise]:
        return shipment.parcel_state, shipment.get_parcel_state_display()

    def last_reported_at(self, shipment: Any) -> datetime | None:
        return shipment.last_event_at

    def parcel_outcome(self, shipment: Any) -> ParcelOutcome | None:
        outcome = PARCEL_OUTCOME.get(shipment.parcel_state)
        if (
            outcome is None
            and shipment.events.filter(event_type__in=NOT_BACK_STATES).exists()
        ):
            return ParcelOutcome.NOT_BACK
        return outcome

    def parcel_outcome_q(self, outcomes: Collection[ParcelOutcome]) -> Q:
        states = [
            state
            for state, outcome in PARCEL_OUTCOME.items()
            if outcome in outcomes
        ]
        # Never a condition across the join: an order without a shipment of
        # ours would read NULL, and drop out of a negation.
        shipments = BoxNowShipment.objects.filter(order=OuterRef("pk"))
        rule = Q(Exists(shipments.filter(parcel_state__in=states)))
        if ParcelOutcome.NOT_BACK not in outcomes:
            return rule
        turned_around = shipments.filter(
            events__event_type__in=NOT_BACK_STATES
        ).exclude(parcel_state__in=PARCEL_OUTCOME)
        return rule | Q(Exists(turned_around))

    def parcel_returned_q(self, since: datetime) -> Q:
        return Q(
            Exists(
                BoxNowShipment.objects.filter(
                    order=OuterRef("pk"),
                    last_event_at__gte=since,
                    parcel_state=BoxNowParcelState.RETURNED,
                )
            )
        )

    def parcel_coming_back_q(self, first: datetime, last: datetime) -> Q:
        shipments = BoxNowShipment.objects.filter(
            order=OuterRef("pk"), last_event_at__range=(first, last)
        )
        turned_around = shipments.filter(
            parcel_state__in=[
                BoxNowParcelState.EXPIRED,
                BoxNowParcelState.ACCEPTED_FOR_RETURN,
            ]
        )
        # A scan on the way back followed one of those.
        scanned_since = shipments.filter(
            events__event_type__in=NOT_BACK_STATES
        ).exclude(parcel_state__in=PARCEL_OUTCOME)
        return Q(Exists(turned_around)) | Q(Exists(scanned_since))

    def holds_the_parcel(self, shipment: Any) -> bool:
        """BOX NOW holds a parcel for the shipment (created, or taken over
        after a P410)."""
        return shipment.has_parcel

    def holds_the_parcel_q(self) -> Q:
        return Q(
            Exists(
                BoxNowShipment.objects.filter(
                    Q(delivery_request_id__gt="") | Q(parcel_id__gt=""),
                    order=OuterRef("pk"),
                )
            )
        )

    def voucher(self, shipment: Any) -> Voucher | None:
        """The parcel BoxNow holds that nobody canceled, else what is known
        of one it may hold.

        Unknown, for staff to settle: a creation handed to them because
        BoxNow may hold a parcel nothing local records
        (``BoxNowMintClaims.STAFF_CHECK_KEY``), a parcel the metadata names
        and nothing has dealt with
        (``BoxNowMintClaims.holds_an_unresolved_parcel``: created after a
        cancel and not yet cancelled at BoxNow, or an orphan), or a claim past
        its time, whose worker stopped. The first two count on a canceled
        shipment too: the parcel is not ours to call canceled. Requested: a
        creation whose claim is out, or whose outcome is uncertain, which
        ``BoxNowUncertainCreation`` settles by itself or hands to staff."""
        metadata = shipment.metadata or {}
        canceled = shipment.parcel_state == BoxNowParcelState.CANCELED
        if shipment.has_parcel and not canceled:
            return Voucher(VoucherState.ISSUED, shipment.parcel_id or "")
        if metadata.get(
            BoxNowMintClaims.STAFF_CHECK_KEY
        ) or BoxNowMintClaims.holds_an_unresolved_parcel(metadata):
            return Voucher(VoucherState.UNKNOWN)
        if canceled:
            return (
                Voucher(VoucherState.CANCELED, shipment.parcel_id or "")
                if shipment.has_parcel
                else None
            )
        if metadata.get("creation_uncertain_at"):
            return Voucher(VoucherState.REQUESTED)
        if not metadata.get("mint_started_at"):
            return None
        return Voucher(
            VoucherState.UNKNOWN
            if BoxNowMintClaims._claim_expired(metadata)
            else VoucherState.REQUESTED
        )

    def shipment_number(self, shipment: Any) -> str:
        return shipment.parcel_id or ""

    def holds_another_parcel_q(self) -> Q:
        return Q(
            Exists(
                BoxNowShipment.objects.filter(
                    order=OuterRef("pk"), parcel_id__isnull=False
                )
                .exclude(parcel_state=BoxNowParcelState.CANCELED)
                .exclude(parcel_id=OuterRef("tracking_number"))
            )
        )

    def apply_last_report(self, shipment: Any) -> None:
        BoxNowTracking.apply_last_report(shipment)

    def unbooked_collections(self) -> QuerySet[BoxNowShipment]:
        return BoxNowTracking.unbooked_collections()

    def collected_cash(self, shipment: Any) -> CollectedCash:
        return BoxNowTracking.collected_cash(
            shipment, parcel_id=shipment.parcel_id
        )

    def awaits_voucher(self, shipment: Any) -> bool:
        return (
            shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
            and self.voucher(shipment) is None
        )

    def canceled_numbers(self, shipment: Any) -> frozenset[str]:
        numbers = {
            parcel["parcel_id"]
            for parcel in (shipment.metadata or {}).get("previous_parcels", [])
            if parcel["parcel_id"]
        } | {
            # Created after the cancel, and canceled at BoxNow too.
            parcel["parcel_id"]
            for parcel in (shipment.metadata or {}).get(
                "minted_after_cancel", []
            )
            if "canceled_at_boxnow" in parcel
        }
        if (
            shipment.parcel_id
            and shipment.parcel_state == BoxNowParcelState.CANCELED
        ):
            numbers.add(shipment.parcel_id)
        return frozenset(numbers)

    def canceled_number_q(self) -> Q:
        number = OuterRef("tracking_number")
        canceled = Q(parcel_state=BoxNowParcelState.CANCELED)
        shipments = BoxNowShipment.objects.filter(
            (Q(parcel_id=number) & canceled)
            | Q(
                Func(
                    F("metadata"),
                    Value(CANCELED_PARCEL_IN_METADATA),
                    JSONObject(number=number),
                    function="jsonb_path_exists",
                    output_field=BooleanField(),
                )
            ),
            order=OuterRef("pk"),
        )
        return Q(Exists(shipments.exclude(Q(parcel_id=number) & ~canceled)))

    def pickup_point_address(self, shipment: Any) -> PostalAddress:
        """The address of the shipment's locker
        (:meth:`address_of_pickup_point`)."""
        return self.address_of_pickup_point(
            {"boxnow_locker_id": shipment.locker_external_id}
        )

    def refresh_pickup_points(self, *, country_code: str) -> None:
        """The daily ``sync_boxnow_lockers`` run, now: BOX NOW lists its
        destinations whole, with no lookup of one by id."""
        BoxNowLockers.sync_lockers()

    def address_of_pickup_point(
        self, location: Mapping[str, str]
    ) -> PostalAddress:
        """The locker's address as BOX NOW lists it. Its destinations carry
        no city field: the city is ``addressLine2`` (BOX NOW API manual
        v7.2, the ``/api/v1/destinations`` example: ``"addressLine2":
        "ΑΘΗΝΑ"``). Read from the catalogue now, so a locker a later sync
        added is found (``PickupPointUnknown`` until then)."""
        return self._address(self._locker(location), location)

    def deliverable_pickup_point(
        self, location: Mapping[str, str], *, country_code: str
    ) -> PostalAddress:
        locker = self._locker(location)
        if locker is not None and not locker.is_active:
            raise PickupPointUnknown(
                f"BOX NOW locker {locker.external_id} is withdrawn."
            )
        address = self._address(locker, location)
        if (locker.country_code or "").upper() != country_code.upper():
            raise PickupPointInAnotherCountry(
                f"BOX NOW locker {locker.external_id} is in "
                f"{locker.country_code}, not {country_code}."
            )
        return address

    @staticmethod
    def _locker(location: Mapping[str, str]):
        external_id = location.get("boxnow_locker_id") or ""
        return BoxNowLocker.objects.filter(external_id=external_id).first()

    @staticmethod
    def _address(locker, location: Mapping[str, str]) -> PostalAddress:
        if locker is None or not (locker.postal_code and locker.address_line_2):
            raise PickupPointUnknown(
                "The address of BOX NOW locker "
                f"{location.get('boxnow_locker_id') or ''} is not known."
            )
        return PostalAddress(
            street=locker.address_line_1,
            street_number="",
            postal_code=locker.postal_code,
            city=locker.address_line_2,
        )

    def erase_recipient_data(
        self, order_ids: list[int], *, buyer_values: dict[int, list[str]]
    ) -> dict[str, int]:
        """The BOX NOW records of the orders, cleared of the recipient:
        each shipment's ``metadata`` at ``BoxNowShipment.PERSONAL_METADATA``
        (the rest stays), and each parcel event's text and the raw body's
        ``BoxNowParcelEvent.PERSONAL_RAW`` (the customer BOX NOW names, its
        text); the events stay. Nothing here is free text staff wrote, so
        *buyer_values* is not read. Run again for orders already erased, it
        clears the events that arrived since."""
        scrubbed = 0
        for shipment in BoxNowShipment.objects.filter(order_id__in=order_ids):
            metadata = shipment.metadata or {}
            if drop_paths(metadata, BoxNowShipment.PERSONAL_METADATA):
                BoxNowShipment.objects.filter(pk=shipment.pk).update(
                    metadata=metadata
                )
                scrubbed += 1

        events = 0
        for event in BoxNowParcelEvent.objects.filter(
            shipment__order_id__in=order_ids
        ):
            raw = (
                event.raw_payload if isinstance(event.raw_payload, dict) else {}
            )
            dropped = drop_paths(raw, BoxNowParcelEvent.PERSONAL_RAW)
            if event.additional_information or dropped:
                event.additional_information = ""
                event.raw_payload = raw
                event.save(
                    update_fields=["additional_information", "raw_payload"]
                )
                events += 1

        return {
            "carrier_pii_scrubbed": scrubbed,
            "carrier_events_scrubbed": events,
        }

    def orders_written_since(self, since: datetime) -> set[int]:
        """The orders BOX NOW wrote a record of since *since*: a shipment
        row or a parcel event, read from the rows written since then."""
        return set(
            BoxNowShipment.objects.filter(updated_at__gte=since).values_list(
                "order_id", flat=True
            )
        ) | set(
            BoxNowParcelEvent.objects.filter(
                created_at__gte=since, shipment__isnull=False
            ).values_list("shipment__order_id", flat=True)
        )

    def recipient_data(self, order_ids: list[int]) -> dict[int, dict]:
        """What BOX NOW reported about each order's recipient, for a data
        export: each parcel event's text and the raw body's
        ``BoxNowParcelEvent.PERSONAL_RAW`` (the customer it names), what
        :meth:`erase_recipient_data` clears."""
        data: dict[int, dict] = {}
        for order_id, text, raw in (
            BoxNowParcelEvent.objects.filter(shipment__order_id__in=order_ids)
            .order_by("event_time")
            .values_list(
                "shipment__order_id", "additional_information", "raw_payload"
            )
        ):
            entry = data.setdefault(order_id, {})
            # A polled event keeps its text in the raw body only.
            polled = pick_paths(raw, (("event", "additionalInformation"),))
            text = text or polled.get("event", {}).get(
                "additionalInformation", ""
            )
            if text:
                entry.setdefault("boxnow_event_texts", []).append(text)
            customer = pick_paths(raw, (("data", "customer"),))
            if customer:
                entry.setdefault("boxnow_customers", []).append(
                    customer["data"]["customer"]
                )
        return {order_id: entry for order_id, entry in data.items() if entry}

    def create_demo_shipment(
        self,
        order: Order,
        row: ShipmentRow,
        *,
        placed_at: datetime,
        now: datetime,
        collect: Money,
        weight_grams: int,
    ) -> Any:
        return boxnow_demo.create_demo_shipment(
            order,
            row,
            placed_at=placed_at,
            now=now,
            collect=collect,
            weight_grams=weight_grams,
        )

    def serialize_shipment(
        self, shipment: Any, *, context: Mapping[str, Any]
    ) -> dict | None:
        return BoxNowShipmentDetailSerializer(shipment, context=context).data

    def checkout_fields(self) -> dict[str, serializers.Field]:
        """The locker of a pickup-point order."""
        return {
            "boxnow_locker_id": serializers.CharField(
                max_length=64,
                required=False,
                allow_blank=True,
                help_text=_("BoxNow APM locker ID from the widget"),
            ),
        }

    def order_shipment_field(self) -> OrderShipmentField:
        return OrderShipmentField(
            name="boxnow_shipment",
            serializer=BoxNowShipmentDetailSerializer,
            help_text=(
                "BoxNow shipment details when shipping_provider.code is "
                "'boxnow', else null."
            ),
        )

    def admin_order_inline(self):
        return BoxNowShipmentOrderInline

    # ------------------------------------------------------------------
    # Validation (called by order/checkout/service._validate_address_data)
    # ------------------------------------------------------------------

    def supported_settlements(
        self, kind: ShippingKind
    ) -> frozenset[PaySettlement] | None:
        """BoxNow collects for a locker parcel, but never cash.

        Nobody meets the shopper: the parcel goes into a compartment
        they open themselves. So ``COURIER_CASH`` is physically
        impossible here — there is no courier to hand notes to and its
        money would simply never be collected.

        ``CARRIER_TERMINAL`` (BOX NOW Αντικαταβολή, marketed in English
        as PAY ON THE GO) is the locker's own collect-before-pickup
        product and is the only one allowed. Note it is NOT a card
        reader on the locker, as this docstring used to claim: BoxNow
        sends a Viva Wallet link after dispatch and activates the
        pickup PIN once the payment clears.

        This is BoxNow's own stated requirement: PAY ON THE GO must be
        a distinct option, and traditional courier COD must not be
        selectable when the delivery method is a locker.

        Note what this replaces. Before ``settlement`` existed the only
        discriminator was ``is_cash_on_delivery``, true for both
        products — so a shopper picking the generic "Αντικαταβολή
        (+1,99 €)" was minted as BoxNow COD *and* charged a
        cash-handling surcharge, then paid by card at a terminal with
        no cash and no courier involved.
        """
        if kind != ShippingKind.PICKUP_POINT:
            return None
        return frozenset(
            {
                PaySettlement.ONLINE,
                PaySettlement.CARRIER_TERMINAL,
                PaySettlement.OFFLINE_TRANSFER,
            }
        )

    # ------------------------------------------------------------------
    # Per-kind feature gating
    # ------------------------------------------------------------------

    def is_kind_enabled(
        self, kind: ShippingKind, *, country_code: str | None
    ) -> bool:
        """Gate BoxNow availability on tenant credentials.

        An unconfigured tenant (no ``Tenant.box_now_*`` credentials)
        gets no BoxNow kind at all — the locker widget and pickup-point
        option must never be offered when we can't actually call the
        BoxNow API on the tenant's behalf.
        """
        return common.is_configured()

    def validate_order_payload(
        self,
        *,
        kind: ShippingKind,
        payload: dict[str, Any],
    ) -> dict[str, list[str]]:
        """Locker required for a locker order, and deliverable: held by
        the catalogue, active and in the delivery country
        (``deliverable_pickup_point``). Order creation refuses it first,
        field-coded and after one resync of the catalogue
        (``OrderCreateFromCartSerializer._deliver_to_pickup_point``).
        """
        if kind != ShippingKind.PICKUP_POINT:
            return {}

        locker_id = payload.get("boxnow_locker_id")
        if not locker_id:
            return {
                "boxnow_locker_id": [
                    str(
                        _(
                            "Select a BOX NOW locker before placing an "
                            "order with locker delivery."
                        )
                    )
                ]
            }

        return self.pickup_point_errors(
            "boxnow_locker_id",
            {"boxnow_locker_id": str(locker_id)},
            country_code=payload.get("country_id") or "",
        )

    def assert_parcel_fits(
        self,
        *,
        kind: ShippingKind,
        items: Iterable[tuple[Any, int]],
    ) -> None:
        """Refuse a cart whose measured items fit no BoxNow compartment."""
        if kind != ShippingKind.PICKUP_POINT:
            return
        derive_compartment(items)

    def parcel_size(
        self,
        *,
        kind: ShippingKind,
        items: Iterable[tuple[Any, int]],
    ) -> int | None:
        """The compartment size the cart packs into: what
        ``resolve_compartment_size`` derives, the store default where the
        products carry no dimensions."""
        if (
            kind != ShippingKind.PICKUP_POINT
            or not boxnow_catalogue.sizes_exist()
        ):
            return None
        try:
            return int(resolve_compartment_size(items))
        except ShippingParcelTooLargeError:
            return None

    def assert_pickup_point_fits(
        self,
        location: Mapping[str, str],
        *,
        items: Iterable[tuple[Any, int]],
    ) -> None:
        """Refuse a locker that does not list the cart's size. A locker
        whose sizes are not known (empty, or missing from BOX NOW's
        catalogue) lists none, so it never fits. BOX NOW's own picker
        shows a locker for a size only when its sizes contain it
        (``shipping_boxnow.catalogue``); a bigger compartment is not
        assumed to take a smaller parcel."""
        if not boxnow_catalogue.sizes_exist():
            return
        locker = self._locker(location)
        if locker is None:
            # A point the catalogue does not hold is refused as unknown
            # by the point's own resolution (``PickupPointUnknown``).
            return
        size = resolve_compartment_size(items)
        if not locker.compartment_sizes:
            raise PickupPointSizeUnknown(
                f"BOX NOW locker {location.get('boxnow_locker_id') or ''} "
                "has no known compartment sizes."
            )
        if int(size) not in locker.compartment_sizes:
            raise PickupPointTooSmall(
                f"BOX NOW locker {location.get('boxnow_locker_id') or ''} "
                f"has no size {int(size)} compartment."
            )

    # ------------------------------------------------------------------
    # Order-creation hooks (Phase 3 abstraction)
    # ------------------------------------------------------------------

    def admin_pages(self) -> AdminPages:
        return AdminPages(
            shipments=(
                AdminPage(
                    "shipping_boxnow.BoxNowShipment",
                    _("BoxNow Shipments"),
                    "package_2",
                    rank=1,
                ),
            ),
            pickup_points=(
                AdminPage("shipping_boxnow.BoxNowLocker", _("BoxNow Lockers")),
            ),
            audit=(
                AdminPage(
                    "shipping_boxnow.BoxNowParcelEvent", _("BoxNow Events")
                ),
            ),
        )

    def shipment_state_variants(self) -> Mapping[str, str]:
        return SHIPMENT_STATE_VARIANT

    def create_shipment_row(
        self,
        order: Order,
        *,
        kind: ShippingKind,
        payload: dict[str, Any],
        items: list[tuple[Any, int]] | None = None,
    ) -> None:
        """Persist the BoxNow shipment row for ``order``.

        Lifted from the inline blocks that previously lived in each
        of the two ``CheckoutService.create_order_from_cart*`` paths.
        Idempotent — re-runs are no-ops because the row already exists.

        Reads:
        * ``boxnow_locker_id`` (string)

        Computes the parcel weight from the cart line items so the
        BoxNow voucher PDF prints the real weight (BoxNow tariffs by
        weight bracket), and the compartment size from their
        dimensions (``shipping_boxnow.packing``).
        """
        if kind != ShippingKind.PICKUP_POINT:
            return
        if BoxNowShipment.objects.filter(order=order).exists():
            return

        locker_id = payload.get("boxnow_locker_id", "") or ""
        compartment_size = resolve_compartment_size(items)

        weight_grams = 0
        if items is not None:
            weight_grams = compute_total_weight_grams(items)

        locker = (
            BoxNowLocker.objects.filter(external_id=locker_id).first()
            if locker_id
            else None
        )

        # Derive paymentMode from the order's SETTLEMENT, not from a
        # broad "is this offline?" boolean.
        #
        # BoxNow's wire enum has only ``prepaid`` and ``cod``, where
        # ``cod`` means "collect at the locker" — the terminal takes a
        # card. So ``cod`` IS the right wire value for PAY ON THE GO;
        # the historical defect was never the enum, it was that two
        # different commercial products both routed to it.
        #
        # Only ``CARRIER_TERMINAL`` may collect here. ``COURIER_CASH``
        # cannot: no POS on a locker round, no cash accepted. It is
        # filtered out of the checkout by ``supported_settlements``, so
        # reaching this branch means the pay-way bypassed that gate —
        # raise rather than quietly minting a voucher that charges a
        # cash-handling fee for a courier who is not involved.
        # ``OFFLINE_TRANSFER`` ships PREPAID: the shopper pays us
        # directly, so BoxNow must collect nothing or it double-charges.
        #
        # ``amountToBeCollected`` is set lazily in
        # ``BoxNowShipmentCreation.create_shipment_for_order`` (Phase 1) once the
        # order's items + shipping_price + fees are fully persisted —
        # ``order.total_price`` is 0 here because items are saved AFTER
        # this row.
        pay_way = getattr(order, "pay_way", None)
        settlement = (
            PaySettlement(pay_way.settlement) if pay_way is not None else None
        )

        if settlement == PaySettlement.COURIER_CASH:
            raise BoxNowUnsupportedSettlementError(
                order_id=order.id,
                settlement=settlement.value,
            )

        payment_mode = (
            BoxNowPaymentMode.COD
            if settlement == PaySettlement.CARRIER_TERMINAL
            else BoxNowPaymentMode.PREPAID
        )

        BoxNowShipment.objects.create(
            order=order,
            locker_external_id=locker_id,
            locker=locker,
            compartment_size=compartment_size,
            weight_grams=weight_grams,
            payment_mode=payment_mode,
        )

    def dispatch_create_shipment_task(
        self, order: Order, *, schema_name: str | None = None
    ) -> None:
        """Enqueue the BoxNow create-shipment Celery task for ``order``."""
        logger.info(
            "BoxNow dispatch: queued create-shipment for order=%s",
            order.id,
            extra={"order_id": order.id, "carrier": "boxnow"},
        )
        # Stamp the caller-captured tenant schema — see the base
        # method's contract. A broker failure is kept as a
        # ``DeferredDispatch`` instead of leaving a paid order with no
        # shipment.
        tenant_celery.dispatch_on_commit(
            boxnow_tasks.create_boxnow_shipment_for_order,
            [order.id],
            schema_name=schema_name,
        )

    # Pricing is a ``ShippingRate`` row now (boxnow/CY/pickup_point,
    # boxnow/GR/pickup_point, ...) — this adapter has no
    # ``live_quote`` override because BoxNow's tariff is contract-flat
    # per partner, not weight- or destination-banded, so the default
    # "no live pricing" behaviour (``rate.price`` unchanged) is correct.
