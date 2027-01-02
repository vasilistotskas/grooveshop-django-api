"""ACS adapter for the generic shipping abstraction."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar

from django.db.models import Exists, Func, JSONField, OuterRef, Q, QuerySet
from django.db.models.functions import JSONArray, JSONObject
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money
from rest_framework import serializers

from core import store_settings
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from shipping.demo import ShipmentRow
from shipping.enum import ParcelOutcome, ShippingKind, VoucherState
from shipping.interfaces import (
    AdminPage,
    AdminPages,
    AttentionRow,
    CollectedCash,
    OrderShipmentField,
    PickupPointInAnotherCountry,
    PickupPointUnknown,
    PostalAddress,
    ShippingCarrierInterface,
    Voucher,
    register_provider,
)
from shipping.models import ShippingRate
from shipping_acs import (
    attention_rows,
    live_quote,
    privacy,
    shipment_rows,
)
from shipping_acs import config as acs_config
from shipping_acs.attention import unremitted_cod_shipments
from shipping_acs.demo import create_demo_shipment
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import (
    AcsShipment,
    AcsStation,
)
from shipping_acs.models.shipment import BACK_IN_STORE
from shipping_acs.serializers.shipment import AcsShipmentDetailSerializer
from shipping_acs.services.cod import AcsCod
from shipping_acs.services.common import PARCEL_OUTCOME
from shipping_acs.services.documents import AcsDocuments
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.services.order_status import AcsOrderStatus
from shipping_acs.services.stations import AcsStations
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from shipping_acs.tasks import vouchers as voucher_tasks
from tenant import celery as tenant_celery
lazy from shipping_acs.admin.inlines import AcsShipmentOrderInline

logger = logging.getLogger(__name__)

# The admin's colour of each shipment state (an Unfold label variant).
SHIPMENT_STATE_VARIANT: dict[str, str] = {
    AcsShipmentState.PENDING_CREATION: "default",
    AcsShipmentState.NEW: "info",
    AcsShipmentState.IN_TRANSIT: "info",
    AcsShipmentState.AT_DESTINATION: "info",
    AcsShipmentState.OUT_FOR_DELIVERY: "info",
    AcsShipmentState.DELIVERED: "success",
    AcsShipmentState.ATTEMPTED: "warning",
    AcsShipmentState.RETURNED: "warning",
    AcsShipmentState.CANCELED: "danger",
    AcsShipmentState.LOST: "danger",
}


@register_provider
class AcsCarrier(ShippingCarrierInterface):
    code: ClassVar[str] = "acs"
    app_label: ClassVar[str | None] = "shipping_acs"
    api_urlconf: ClassVar[str | None] = "shipping_acs.urls"
    attention_models: ClassVar[tuple[str, ...]] = (
        "shipping_acs.AcsShipment",
        "shipping_acs.AcsCodPayout",
        "shipping_acs.AcsUnrecognisedVoucher",
        "shipping_acs.AcsVoucherHold",
    )
    shipment_relation: ClassVar[str | None] = "acs_shipment"
    # The detail serializer lists the tracking events and the station.
    order_detail_prefetches: ClassVar[tuple[str, ...]] = (
        "acs_shipment",
        "acs_shipment__events",
        "acs_shipment__station_destination",
    )

    # An order keeps the voucher here also when another parcel's number took
    # its place on the order.
    admin_order_search_fields: ClassVar[tuple[str, ...]] = (
        "acs_shipment__voucher_no",
    )

    location_keys: ClassVar[tuple[str, ...]] = (
        "acs_station_external_id",
        "acs_station_branch",
    )
    # After BOX NOW's in the API bodies, where they have always been.
    field_rank: ClassVar[int] = 1
    # ACS's public Vue SPA at ``webapp.acscourier.net`` reads the voucher
    # number from the URL path (NOT a query string) and runs the search
    # on page load. The older ``/el/track-and-trace/?p={number}`` URL on
    # the main site is a generic search page that ignores query
    # parameters, which is why the path deep-links.
    tracking_url_template: ClassVar[str | None] = (
        "https://webapp.acscourier.net/track-shipment/{number}"
    )

    def create_shipment(
        self,
        order: Order,
        *,
        kind: ShippingKind,
        payload: dict[str, Any] | None = None,
    ) -> AcsShipment:

        return AcsVoucherMinting.create_voucher_for_order(order)

    def cancel_shipment(self, shipment: Any, *, reason: str = "") -> None:
        AcsVoucherRepairs.cancel_voucher(shipment, reason=reason)

    def can_cancel_shipment(self, shipment: Any) -> bool:
        return AcsVoucherRepairs.can_cancel_voucher(shipment)

    def has_label(self, shipment: Any) -> bool:
        return shipment.standing_number is not None

    def fetch_label_bytes(
        self, shipment: Any, *, by_store_staff: bool
    ) -> bytes:
        return AcsDocuments.fetch_label_bytes(
            shipment, by_store_staff=by_store_staff
        )

    def fetch_tracking_events(self, shipment: Any) -> list[dict[str, Any]]:
        # Polling-only — caller dispatches via the Celery task.
        return []

    def shipment_state(self, shipment: Any) -> tuple[str, StrOrPromise]:
        return shipment.shipment_state, shipment.get_shipment_state_display()

    def last_reported_at(self, shipment: Any) -> datetime | None:
        return shipment.last_event_at

    def parcel_outcome(self, shipment: Any) -> ParcelOutcome | None:
        if shipment.is_back_in_store:
            return ParcelOutcome.RETURNED
        return PARCEL_OUTCOME.get(shipment.shipment_state)

    def parcel_outcome_q(self, outcomes: Collection[ParcelOutcome]) -> Q:
        states = [
            state
            for state, outcome in PARCEL_OUTCOME.items()
            if outcome in outcomes
        ]
        # Never a condition across the join: an order without a shipment of
        # ours would read NULL, and drop out of a negation.
        shipments = AcsShipment.objects.filter(order=OuterRef("pk"))
        rule = Q(
            Exists(
                shipments.filter(shipment_state__in=states).exclude(
                    **BACK_IN_STORE
                )
            )
        )
        if ParcelOutcome.RETURNED not in outcomes:
            return rule
        return rule | Q(Exists(shipments.filter(**BACK_IN_STORE)))

    def parcel_returned_q(self, since: datetime) -> Q:
        return Q(
            Exists(
                AcsShipment.objects.filter(
                    order=OuterRef("pk"),
                    last_event_at__gte=since,
                    **BACK_IN_STORE,
                )
            )
        )

    def parcel_coming_back_q(self, first: datetime, last: datetime) -> Q:
        return Q(
            Exists(
                AcsShipment.objects.filter(
                    order=OuterRef("pk"),
                    last_event_at__range=(first, last),
                    shipment_state=AcsShipmentState.RETURNED,
                ).exclude(**BACK_IN_STORE)
            )
        )

    def holds_the_parcel_q(self) -> Q:
        return Q(
            Exists(
                AcsShipment.objects.filter(
                    order=OuterRef("pk"), voucher_no__gt=""
                )
            )
        )

    def voucher(self, shipment: Any) -> Voucher | None:
        """The voucher ACS minted (or staff adopted), else the request for
        one that may have reached ACS: a mint claim is out, or its outcome is
        unknown (``AcsMintClaims``). A claim past its time is unknown too: its
        worker stopped. A request the voucher hold keeps from ACS holds no
        claim and was never sent.

        A cancel leaves ``voucher_no`` on the row, so it ends the voucher
        and not a request: canceled before staff resolved a lost request,
        the shipment still has ACS holding a voucher, or about to mint one
        for the address it was sent with (a late answer saves it), until
        staff adopt it, request again or close the check
        (``AcsVoucherRepairs``)."""
        canceled = shipment.shipment_state == AcsShipmentState.CANCELED
        if shipment.voucher_no and not canceled:
            return Voucher(VoucherState.ISSUED, shipment.voucher_no)
        metadata = shipment.metadata or {}
        claim = metadata.get("mint_started_at")
        if shipment.voucher_request_unknown_at is not None or (
            claim is not None
            and AcsMintClaims._claim_in_flight(metadata, "mint_started_at")
            is None
        ):
            return Voucher(VoucherState.UNKNOWN)
        if claim is not None:
            return Voucher(VoucherState.REQUESTED)
        if shipment.voucher_no:
            return Voucher(VoucherState.CANCELED, shipment.voucher_no)
        return None

    def shipment_number(self, shipment: Any) -> str:
        return shipment.voucher_no or ""

    def parcel_numbers(self, shipment: Any) -> frozenset[str]:
        """With the child vouchers of an order that ships in several boxes."""
        children = (shipment.metadata or {}).get("multipart_vouchers") or []
        return super().parcel_numbers(shipment) | frozenset(children)

    @staticmethod
    def _under_orders_number_q() -> Q:
        number = OuterRef("tracking_number")
        return Q(voucher_no=number) | Q(
            metadata__contains=JSONObject(multipart_vouchers=JSONArray(number))
        )

    def under_orders_number_q(self) -> Q:
        return Q(
            Exists(
                AcsShipment.objects.filter(
                    self._under_orders_number_q(),
                    order=OuterRef("pk"),
                )
            )
        )

    def holds_another_parcel_q(self) -> Q:
        return Q(
            Exists(
                AcsShipment.objects.filter(
                    order=OuterRef("pk"), voucher_no__isnull=False
                )
                .exclude(shipment_state=AcsShipmentState.CANCELED)
                .exclude(self._under_orders_number_q())
            )
        )

    def apply_last_report(self, shipment: Any) -> None:
        AcsOrderStatus._apply_order_status_transition(shipment)

    def unbooked_collections(self) -> QuerySet[AcsShipment]:
        return AcsCod.unbooked_collections()

    def collects_cash(self, shipment: Any) -> bool:
        return AcsCod.collects_cash(shipment)

    def cash_not_paid_out_q(self, before: datetime) -> Q:
        return Q(
            Exists(
                unremitted_cod_shipments(before).filter(order=OuterRef("pk"))
            )
        )

    def collected_cash(self, shipment: Any) -> CollectedCash:
        return AcsCod.collected_cash(shipment, voucher_no=shipment.voucher_no)

    def disown_cash(self, cash: CollectedCash) -> None:
        AcsCod.release_payout(cash.reference)

    def awaits_voucher(self, shipment: Any) -> bool:
        return (
            shipment.shipment_state == AcsShipmentState.PENDING_CREATION
            and self.voucher(shipment) is None
        )

    def canceled_numbers(self, shipment: Any) -> frozenset[str]:
        numbers = set((shipment.metadata or {}).get("previous_vouchers", []))
        if (
            shipment.voucher_no
            and shipment.shipment_state == AcsShipmentState.CANCELED
        ):
            numbers.add(shipment.voucher_no)
        return frozenset(numbers)

    def canceled_number_q(self) -> Q:
        number = OuterRef("tracking_number")
        canceled = Q(shipment_state=AcsShipmentState.CANCELED)
        shipments = AcsShipment.objects.filter(
            (Q(voucher_no=number) & canceled)
            | Q(
                metadata__previous_vouchers__contains=Func(
                    number, function="to_jsonb", output_field=JSONField()
                )
            ),
            order=OuterRef("pk"),
        )
        return Q(Exists(shipments.exclude(Q(voucher_no=number) & ~canceled)))

    def pickup_point_address(self, shipment: Any) -> PostalAddress | None:
        """The station's address, only from the catalogue row of the exact
        station ACS books: the (external_id, branch_code) pair the voucher
        carries, read from the catalogue now, so a pair a later sync added
        is found. ``station_destination`` may be a row of the same area but
        another branch (the code-only fallback when the pair was not in the
        catalogue at checkout), whose address the receipt must not name; a
        booking without a branch names only the row without one, never the
        first station of its area."""
        if shipment.delivery_kind != ShippingKind.PICKUP_POINT:
            return None
        return self.address_of_pickup_point(
            {
                "acs_station_external_id": (
                    shipment.station_destination_external_id
                ),
                "acs_station_branch": shipment.station_branch_destination,
            }
        )

    def refresh_pickup_points(self, *, country_code: str) -> None:
        """``sync_acs_stations`` for the order's country, now: ACS lists
        its stations per country and kind, with no lookup of one by id."""
        AcsStations.sync_stations(country=country_code)

    def address_of_pickup_point(
        self, location: Mapping[str, str]
    ) -> PostalAddress:
        """The address of the exact station ``location`` names: its
        (external_id, branch) pair, a blank branch naming only the row
        without one, read from the catalogue now."""
        return self._address(self._station(location), location)

    def deliverable_pickup_point(
        self, location: Mapping[str, str], *, country_code: str
    ) -> PostalAddress:
        station = self._station(location)
        if station is not None and not station.is_active:
            raise PickupPointUnknown(
                f"ACS station {station.external_id} "
                f"{station.branch_code} is withdrawn."
            )
        address = self._address(station, location)
        if (station.country_code or "").upper() != country_code.upper():
            raise PickupPointInAnotherCountry(
                f"ACS station {station.external_id} {station.branch_code} "
                f"is in {station.country_code}, not {country_code}."
            )
        return address

    @staticmethod
    def _station(location: Mapping[str, str]):
        return AcsStation.objects.filter(
            external_id=location.get("acs_station_external_id") or "",
            branch_code=location.get("acs_station_branch") or "",
        ).first()

    @staticmethod
    def _address(station, location: Mapping[str, str]) -> PostalAddress:
        if station is None or not (station.postal_code and station.city):
            raise PickupPointUnknown(
                "The address of ACS station "
                f"{location.get('acs_station_external_id') or ''} "
                f"{location.get('acs_station_branch') or ''} is not known."
            )
        return PostalAddress(
            street=station.address_line_1,
            street_number="",
            postal_code=station.postal_code,
            city=station.city,
        )

    def erase_recipient_data(
        self, order_ids: list[int], *, buyer_values: dict[int, list[str]]
    ) -> dict[str, int]:
        return privacy.erase_recipient_data(
            order_ids, buyer_values=buyer_values
        )

    def orders_written_since(self, since: datetime) -> set[int]:
        return privacy.orders_written_since(since)

    def recipient_data(self, order_ids: list[int]) -> dict[int, dict]:
        return privacy.recipient_data(order_ids)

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

        return create_demo_shipment(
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
        return AcsShipmentDetailSerializer(shipment, context=context).data

    def checkout_fields(self) -> dict[str, serializers.Field]:
        """The station of a pickup-point order, and the per-order
        overrides of the voucher (order creation alone)."""
        return {
            "acs_station_external_id": serializers.CharField(
                max_length=32,
                required=False,
                allow_blank=True,
                help_text=_(
                    "ACS Smartpoint / shop external ID (Phase 2 "
                    "pickup-point flow)."
                ),
            ),
            "acs_station_branch": serializers.CharField(
                max_length=32,
                required=False,
                allow_blank=True,
                help_text=_("ACS_Station_Branch_Destination value."),
            ),
            "acs_charge_type": serializers.ChoiceField(
                choices=[(1, _("Prepaid")), (2, _("Cash on delivery"))],
                required=False,
                # No ``default=``: when the field is absent, DRF omits
                # it from ``validated_data`` so the carrier's own default
                # (``AcsChargeType.COD``, ``create_shipment_row``) wins.
                # Our ACS contract is COD-only; PREPAID is rejected at
                # the API. A ``default=1`` once leaked PREPAID past the
                # carrier fix (orders 53, 55, 56). The field stays an
                # optional override so staff can flip one order back to
                # PREPAID if the contract ever allows it.
                help_text=_(
                    "Optional per-order ACS Charge_Type override. Leave "
                    "unset to use the carrier-level default (COD on a "
                    "COD-only contract). Setting this here only makes "
                    "sense if the ACS commercial contract permits the "
                    "chosen value — invalid combinations are rejected by "
                    "ACS_Create_Voucher."
                ),
            ),
            "acs_item_quantity": serializers.IntegerField(
                required=False,
                min_value=1,
                max_value=20,
                # No ``default=``, as for ``acs_charge_type``: the
                # carrier's default is one parcel per order. Set it only
                # when one order ships in several boxes; ACS then mints a
                # parent voucher and N-1 child vouchers.
                help_text=_(
                    "Optional per-order override for ACS Item_Quantity "
                    "(number of physical parcels in the shipment). "
                    "Defaults to 1. Must NOT be set for Smartpoint pickup "
                    "— ACS rejects multipart vouchers on lockers."
                ),
            ),
        }

    def order_shipment_field(self) -> OrderShipmentField:
        return OrderShipmentField(
            name="acs_shipment",
            serializer=AcsShipmentDetailSerializer,
            help_text=(
                "ACS shipment details when the order's shipping provider "
                "is ACS, else null."
            ),
        )

    def admin_order_inline(self):
        return AcsShipmentOrderInline

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate_order_payload(
        self,
        *,
        kind: ShippingKind,
        payload: dict[str, Any],
    ) -> dict[str, list[str]]:
        if kind != ShippingKind.PICKUP_POINT:
            return {}
        if not payload.get("acs_station_external_id"):
            error: str = str(
                _(
                    "Select an ACS Smartpoint locker before placing an "
                    "order with locker delivery."
                )
            )
            return {"acs_station_external_id": [error]}
        return self.pickup_point_errors(
            "acs_station_external_id",
            {
                "acs_station_external_id": payload["acs_station_external_id"],
                "acs_station_branch": payload.get("acs_station_branch") or "",
            },
            country_code=payload.get("country_id") or "",
        )

    # ------------------------------------------------------------------
    # Per-kind feature gating
    # ------------------------------------------------------------------

    def supported_settlements(
        self, kind: ShippingKind
    ) -> frozenset[PaySettlement] | None:
        """ACS collects at the door or its counter — never at a locker.

        The courier carries cash and a POS, so ``COURIER_CASH`` is its
        native collect-on-delivery product for both kinds. What ACS
        cannot do is ``CARRIER_TERMINAL``: that is BoxNow's locker
        machine, and putting such a pay-way on an ACS voucher would ask
        a courier to collect money the shopper is meant to pay at a
        different company's hardware.

        The exclusion is the point of declaring this at all. Both
        products used to look identical through
        ``PayWay.is_cash_on_delivery``, so nothing stopped them
        crossing carriers.
        """
        return frozenset(
            {
                PaySettlement.ONLINE,
                PaySettlement.COURIER_CASH,
                PaySettlement.OFFLINE_TRANSFER,
            }
        )

    def is_kind_enabled(
        self, kind: ShippingKind, *, country_code: str | None
    ) -> bool:
        """Gate ACS availability on tenant credentials and, for lockers,
        on the stations the picker would list.

        An unconfigured tenant (no ``Tenant.acs_*`` credentials) gets
        NEITHER kind — ACS is entirely unavailable, not just missing
        Smartpoint. Beyond that:

        Home delivery rides on ``ShippingProvider.is_active`` only —
        the same master switch ops use to enable ACS overall.
        Locker pickup also needs the nightly ``sync_acs_stations`` to
        have filled the cache: the kind is enabled only while an active
        ``AcsStation`` of a locker kind exists for ``country_code``, the
        very rows the station picker lists, so checkout never offers a
        picker with nothing in it.

        ``country_code=None`` means "any country" (the pay-way filter
        has no destination yet): enabled when a locker station exists in
        any country. That keeps ACS a candidate whenever it could serve
        the kind somewhere, so its pay-way rules join the intersection
        instead of being dropped, and a pay way ACS would refuse is never
        offered on the strength of not knowing the country.
        """
        if country_code is not None:
            return country_code.upper() in self.kind_enabled_countries(
                kind, [country_code]
            )
        if not acs_config.is_configured():
            return False
        if kind != ShippingKind.PICKUP_POINT:
            return True

        return AcsStation.objects.filter(
            is_active=True, shop_kind__in=acs_config.all_locker_kinds()
        ).exists()

    def kind_enabled_countries(
        self, kind: ShippingKind, country_codes: Iterable[str]
    ) -> frozenset[str]:
        """:meth:`is_kind_enabled` for a set of countries in one query of
        the stations (and one of the carrier's locker kinds per country).
        """
        codes = {code.upper() for code in country_codes}
        if not codes or not acs_config.is_configured():
            return frozenset()
        if kind != ShippingKind.PICKUP_POINT:
            return frozenset(codes)

        kinds = acs_config.shop_kinds_by_country(codes)
        found = (
            AcsStation.objects.filter(is_active=True, country_code__in=codes)
            .values_list("country_code", "shop_kind")
            .distinct()
        )
        return frozenset(
            country
            for country, shop_kind in found
            if shop_kind in kinds[country]
        )

    # ------------------------------------------------------------------
    # Order-creation hooks (Phase 3 abstraction)
    # ------------------------------------------------------------------

    def admin_pages(self) -> AdminPages:
        return AdminPages(
            shipments=(
                AdminPage(
                    "shipping_acs.AcsShipment",
                    _("ACS Shipments"),
                    "local_shipping",
                ),
                AdminPage(
                    "shipping_acs.AcsUnrecognisedVoucher",
                    _("ACS vouchers matching no order"),
                    "qr_code",
                ),
                AdminPage(
                    "shipping_acs.AcsVoucherHold",
                    _("ACS voucher holds"),
                    "pause_circle",
                ),
            ),
            pickup_points=(
                AdminPage("shipping_acs.AcsStation", _("ACS Stations")),
            ),
            audit=(
                AdminPage(
                    "shipping_acs.AcsTrackingEvent", _("ACS Tracking Events")
                ),
                AdminPage("shipping_acs.AcsApiCall", _("ACS API Calls")),
            ),
            reconciliation=(
                AdminPage("shipping_acs.AcsPickupList", _("ACS Pickup Lists")),
                AdminPage(
                    "shipping_acs.AcsPickupListRun", _("ACS Pickup List Runs")
                ),
                AdminPage("shipping_acs.AcsCodPayout", _("ACS COD Payouts")),
            ),
        )

    def shipment_state_variants(self) -> Mapping[str, str]:
        return SHIPMENT_STATE_VARIANT

    def attention_counts(self, now: datetime) -> dict[str, int]:
        return attention_rows.attention_counts(now)

    def attention_rows(
        self, counts: Mapping[str, int]
    ) -> tuple[AttentionRow, ...]:
        return attention_rows.attention_rows(counts)

    def create_shipment_row(
        self,
        order: Order,
        *,
        kind: ShippingKind,
        payload: dict[str, Any],
        items: list[tuple[Any, int]] | None = None,
    ) -> None:
        shipment_rows.create_shipment_row(
            order, kind=kind, payload=payload, items=items
        )

    def follow_pay_way(self, shipment: Any, order: Order) -> None:
        shipment._change_reason = "Payment method of the order changed"
        shipment.save(
            update_fields=[
                *shipment_rows.set_cash(
                    shipment, taken=shipment_rows.takes_cash(order)
                ),
                "updated_at",
            ]
        )

    def dispatch_create_shipment_task(
        self, order: Order, *, schema_name: str | None = None
    ) -> None:
        """Enqueue the ACS create-voucher Celery task for ``order``."""
        logger.info(
            "ACS dispatch: queued voucher mint for order=%s",
            order.id,
            extra={"order_id": order.id, "carrier": "acs"},
        )
        # Stamp the caller-captured tenant schema so the worker binds
        # the right store even when this dispatch is deferred past the
        # request's schema context (see the base method's contract). A
        # broker failure is kept as a ``DeferredDispatch`` instead of
        # leaving a paid order with no voucher.
        tenant_celery.dispatch_on_commit(
            voucher_tasks.create_acs_voucher_for_order,
            [order.id],
            schema_name=schema_name,
        )

    # ------------------------------------------------------------------
    # Pricing
    # ------------------------------------------------------------------

    def live_quote(
        self,
        *,
        rate: ShippingRate,
        country_code: str,
        region_id: str | None = None,
        weight_grams: int | None = None,
        currency: str,
        cached_only: bool = False,
    ) -> Decimal | None:
        """Optional live quote via ``ACS_Price_Calculation``.

        ``rate.price`` (was ``ACS_SHIPPING_PRICE``) remains the source
        of truth when ``ACS_DYNAMIC_PRICING_ENABLED`` is off OR when
        the live API call fails — a transient ACS outage must never
        block checkout.

        ``cached_only`` never calls ACS: it answers from the cache (a
        price, or the remembered "no live price"), and raises
        ``ShippingLivePriceUnresolvedError`` when the cache holds neither.
        """
        if not bool(
            store_settings.store_setting("ACS_DYNAMIC_PRICING_ENABLED")
        ):
            return None

        quote = live_quote._fetch_live_quote(
            country_id=country_code,
            region_id=region_id,
            currency=currency,
            weight_grams=weight_grams,
            cached_only=cached_only,
        )
        if quote is None:
            return None
        amount, _currency = quote
        return Decimal(str(amount))
