from typing import ClassVar

from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from djmoney.models.fields import MoneyField
from djmoney.money import Money

from core.history import ChangeOnlyHistoricalRecords
from core.models import TimeStampMixinModel, UUIDModel
from shipping.enum import ShippingKind
from shipping.querysets import ShipmentManager
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.enum.cod_payment_way import AcsCodPaymentWay
from shipping_acs.enum.shipment_state import (
    TERMINAL_STATES,
    AcsShipmentState,
)
from tenant.staff_actors import (
    StaffActor,
    history_user_getter,
    history_user_setter,
)
lazy from shipping_acs.models.tracking_event import AcsTrackingEvent

#: A returned parcel ACS delivered back to the store. ACS answers
#: ``shipment_status`` 6 ("to be returned") when the parcel turns around, and 7
#: with both flags once the sender has it (its REST manual, April 2026,
#: ``ACS_TrackingSummary``). ``returned_flag`` is 1 from the start.
BACK_IN_STORE = {
    "shipment_state": AcsShipmentState.RETURNED,
    "returned_flag": "1",
    "delivery_flag": "1",
}


class AcsShipment(UUIDModel, TimeStampMixinModel):
    """One-to-one record linking an Order to an ACS voucher.

    Created with ``shipment_state=PENDING_CREATION`` at order-creation
    time.  After the Celery task succeeds, ``voucher_no`` is populated
    and ``Order.tracking_number`` is updated via ``add_tracking_info``.

    ``station_destination_external_id`` is denormalised so a deleted
    ``AcsStation`` row never orphans the shipment.
    """

    id = models.BigAutoField(primary_key=True)

    order = models.OneToOneField(
        "order.Order",
        on_delete=models.CASCADE,
        related_name="acs_shipment",
        verbose_name=_("Order"),
    )

    # ── ACS identifiers ──────────────────────────────────────────────
    # null=True (not blank=""): Postgres treats NULL as distinct in
    # UNIQUE constraints, so multiple "pending creation" rows can
    # coexist before the ACS API assigns real numbers (matches the
    # BoxNow pattern at src/shipping_boxnow/models/shipment.py).
    voucher_no = models.CharField(
        _("Voucher number"),
        max_length=20,
        unique=True,
        null=True,
        blank=True,
        default=None,
        help_text=_(
            "10-digit ACS voucher (Voucher_No from ACS_Create_Voucher)."
        ),
    )

    voucher_request_unknown_at = models.DateTimeField(
        _("Voucher request outcome unknown since"),
        null=True,
        blank=True,
        help_text=_(
            "Set when a voucher request was sent to ACS and its answer was "
            "lost (a timeout, a dropped connection, a server error, or a "
            "worker that stopped before saving). ACS may hold a voucher for "
            "this order, so no new request is sent while this is set. Staff "
            "clear it with “Adopt ACS voucher” or “No voucher at ACS: "
            "request again”."
        ),
    )
    voucher_request_held_at = models.DateTimeField(
        _("Voucher request held since"),
        null=True,
        blank=True,
        help_text=_(
            "Set when the voucher request was not sent because ACS was "
            "failing (an ACS voucher hold was in force). Nothing reached "
            "ACS; the request is sent automatically once ACS answers "
            "again."
        ),
    )
    voucher_request_retried_at = models.DateTimeField(
        _("Held voucher request last retried at"),
        null=True,
        blank=True,
        help_text=_(
            "When issue_held_acs_vouchers last sent this held request. It "
            "sends the one it tried longest ago first, so a request that "
            "cannot be sent never keeps the others waiting."
        ),
    )

    # ── Pickup list (daily manifest) ────────────────────────────────
    pickup_list = models.ForeignKey(
        "shipping_acs.AcsPickupList",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="shipments",
        verbose_name=_("Pickup list"),
    )
    label_printed_at = models.DateTimeField(
        _("Label printed at"),
        null=True,
        blank=True,
        help_text=_(
            "When the label of this voucher was first printed. The bulk "
            "label printing sets it, and so does a staff member's download "
            "of one voucher, unless the store setting "
            "ACS_SINGLE_DOWNLOAD_MARKS_PRINTED is off. A customer's "
            "download never does. ACS refuses to issue the daily pickup "
            "list while any voucher on it is unprinted, so this shows which "
            "ones are left BEFORE the 16:30 manifest run. Advisory only: a "
            "label printed from ACS's own portal never reaches this code, "
            "so nothing gates on it."
        ),
    )

    # ── Destination (Phase 2 = locker; Phase 1 always None) ─────────
    station_destination = models.ForeignKey(
        "shipping_acs.AcsStation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="shipments",
        verbose_name=_("Destination station"),
    )
    station_destination_external_id = models.CharField(
        _("Destination station external ID"),
        max_length=32,
        blank=True,
        default="",
        help_text=_(
            "Denormalised ACS_SHOP_STATION_ID — preserved even if the "
            "AcsStation row is deleted."
        ),
    )
    station_branch_destination = models.CharField(
        _("Destination branch"),
        max_length=32,
        blank=True,
        default="",
        help_text=_("Acs_Station_Branch_Destination value."),
    )
    delivery_kind = models.CharField(
        _("Delivery kind"),
        max_length=32,
        choices=ShippingKind.choices,
        default=ShippingKind.HOME_DELIVERY,
    )

    # ── State + parcel parameters ───────────────────────────────────
    shipment_state = models.CharField(
        _("Shipment state"),
        max_length=32,
        choices=AcsShipmentState.choices,
        default=AcsShipmentState.PENDING_CREATION,
    )
    weight_grams = models.PositiveIntegerField(
        _("Weight (grams)"),
        default=0,
        help_text=_(
            "Internal grams; converted to kilograms (>= 0.5) at API call "
            "time per ACS Weight requirements."
        ),
    )
    item_quantity = models.PositiveSmallIntegerField(
        _("Item quantity"),
        default=1,
    )

    # ── Charge / COD ────────────────────────────────────────────────
    # Default is COD, matching the carrier-level default in
    # ``shipping_acs.carrier.AcsCarrier.create_shipment_row``. Our
    # ACS commercial contract is COD-only — PREPAID requests are
    # rejected with "Μη αποδεκτή τιμή χρέωσης μεταφορικών". Keeping
    # the model default in lockstep with the carrier default means a
    # future code path that creates an ``AcsShipment`` without
    # explicitly passing ``charge_type`` (an easy mistake) still
    # produces a working voucher — defence-in-depth alongside the
    # serializer field (no default) and the carrier method (COD
    # fallback). See orders 53/55/56 and memory
    # ``project_acs_contract_cod_only`` for the original incident.
    charge_type = models.PositiveSmallIntegerField(
        _("Charge type"),
        choices=AcsChargeType.choices,
        default=AcsChargeType.COD,
    )
    cod_amount = MoneyField(
        _("COD amount"),
        max_digits=11,
        decimal_places=2,
        default=Money(0, "EUR"),
        default_currency="EUR",
        help_text=_(
            "Amount collected at delivery. Required when "
            "``charge_type`` = COD; ignored otherwise."
        ),
    )
    cod_payment_way = models.PositiveSmallIntegerField(
        _("COD payment way"),
        choices=AcsCodPaymentWay.choices,
        null=True,
        blank=True,
    )
    delivery_products = models.CharField(
        _("Delivery products"),
        max_length=64,
        blank=True,
        default="",
        help_text=_(
            "Comma-separated Acs_Delivery_Products codes "
            "(COD, REC, SAT, RDO …)."
        ),
    )

    # ── Tracking poller bookkeeping ─────────────────────────────────
    delivery_flag = models.CharField(
        _("Delivery flag"),
        max_length=4,
        blank=True,
        default="",
        help_text=_("Raw delivery_flag value from ACS_Trackingsummary."),
    )
    returned_flag = models.CharField(
        _("Returned flag"),
        max_length=4,
        blank=True,
        default="",
    )
    raw_shipment_status = models.CharField(
        _("Raw shipment status"),
        max_length=8,
        blank=True,
        default="",
    )
    delivery_date = models.DateTimeField(
        _("Delivery date"), null=True, blank=True
    )
    last_polled_at = models.DateTimeField(
        _("Last polled at"),
        null=True,
        blank=True,
        help_text=_("When ACS was last asked about this shipment."),
    )
    next_poll_at = models.DateTimeField(
        _("Next poll at"),
        null=True,
        blank=True,
        help_text=_(
            "When ACS is asked about this shipment again: every run once "
            "ACS knows the voucher, less and less often while it does not."
        ),
    )
    tracking_unknown_since = models.DateTimeField(
        _("Tracking unknown since"),
        null=True,
        blank=True,
        help_text=_(
            "When ACS first answered that it does not know the voucher; "
            "empty once it does. ACS knows a voucher from the parcel's "
            "first scan."
        ),
    )
    last_event_at = models.DateTimeField(
        _("Last event at"), null=True, blank=True
    )
    summary_changed_at = models.DateTimeField(
        _("Summary changed at"),
        null=True,
        blank=True,
        help_text=_(
            "When ACS's tracking summary last said something new of the "
            "parcel, with or without a new event."
        ),
    )
    cancel_requested_at = models.DateTimeField(
        _("Cancel requested at"), null=True, blank=True
    )
    arrival_notified_at = models.DateTimeField(
        _("Arrival notified at"),
        null=True,
        blank=True,
        help_text=_(
            "When the customer was told the parcel is out for delivery. "
            "ACS's shipment_status is a snapshot of the parcel's current "
            "leg, not a monotonic sequence: a parcel loaded on a vehicle "
            "(4), returned to the depot at end of shift (3) and loaded "
            "again next morning (4) re-enters OUT_FOR_DELIVERY, and the "
            "notification fired on every edge. Set once, under the same "
            "lock as the state change."
        ),
    )
    stale_alert_sent = models.BooleanField(
        _("Stale alert sent"),
        default=False,
        help_text=_(
            "Set by check_stale_acs_shipments after admins were alerted "
            "that this shipment shows no tracking movement; cleared "
            "automatically when a new tracking event arrives."
        ),
    )

    # ── COD settled outside ACS ─────────────────────────────────────
    # Deliberately NOT an AcsCodPayout: that table is ACS's own
    # statement and a hand-made row would forge it. This is the
    # merchant's explicit, audited claim that the cash arrived by
    # another route (history records the stamp like any other field).
    cod_received_outside_acs_at = models.DateTimeField(
        _("COD received outside ACS at"),
        null=True,
        blank=True,
        help_text=_(
            "When an operator recorded that the merchant received this "
            "parcel's COD money by a route ACS never reported. Clears the "
            "unremitted-COD alert for the parcel; ACS's own payout rows "
            "are untouched."
        ),
    )
    cod_received_outside_acs_by_id = models.BigIntegerField(
        _("COD received outside ACS by"),
        null=True,
        blank=True,
        help_text=_(
            "Operator who recorded the settlement. Id of a platform staff account (public schema), not a store user. Read it through the matching accessor."
        ),
    )
    cod_received_outside_acs_by = StaffActor()
    cod_received_outside_acs_note = models.TextField(
        _("COD received outside ACS note"),
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "How and when the money arrived (bank transfer reference, "
            "hand delivery, ...), as written by the operator."
        ),
    )

    metadata = models.JSONField(
        _("Metadata"),
        default=dict,
        blank=True,
        help_text=_(
            "Multipart child voucher numbers, last create-voucher "
            "response, last error envelope, cached POD URL."
        ),
    )
    #: The fields that say where the voucher delivers to: locked with the
    #: order's delivery address while the order has a live voucher
    #: (``order.edit_rules``).
    DESTINATION_FIELDS: ClassVar[tuple[str, ...]] = (
        "delivery_kind",
        "station_destination",
        "station_destination_external_id",
        "station_branch_destination",
    )
    #: The paths inside ``metadata`` that hold the recipient's own data:
    #: the failed request kept with its error (name, address, phone), the
    #: customer's note the voucher carried, and the reason the order was
    #: canceled with. GDPR erasure removes them
    #: (``AcsCarrier.erase_recipient_data``).
    PERSONAL_METADATA: ClassVar[tuple[tuple[str, ...], ...]] = (
        ("last_error",),
        ("create_request", "Delivery_Notes"),
        ("cancel_reason",),
    )

    # Audit trail for voucher mint, state transitions, cancellation,
    # COD reconciliation. Mirrors product.Product.history. Listed
    # ``excluded_fields`` to keep history rows lean — the metadata
    # bag and the polling timestamps churn frequently and aren't
    # part of the audit story.
    history = ChangeOnlyHistoricalRecords(
        excluded_fields=[
            "metadata",
            "last_polled_at",
            "next_poll_at",
            "tracking_unknown_since",
            "summary_changed_at",
            "voucher_request_retried_at",
            "updated_at",
            "stale_alert_sent",
        ],
        # A staff id, not a relation to the store's shoppers: see
        # ``tenant.staff_actors``.
        history_user_id_field=models.BigIntegerField(null=True),
        history_user_getter=history_user_getter,
        history_user_setter=history_user_setter,
    )

    objects: ShipmentManager[AcsShipment] = ShipmentManager()
    events: RelatedManager[AcsTrackingEvent]
    #: What the next history row says of its save (simple-history).
    _change_reason: str

    class Meta(TypedModelMeta):
        verbose_name = _("ACS shipment")
        verbose_name_plural = _("ACS shipments")
        ordering = ["-created_at"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["voucher_no"], name="acs_shipment_voucher_ix"),
            BTreeIndex(fields=["shipment_state"], name="acs_shipment_state_ix"),
            BTreeIndex(fields=["pickup_list"], name="acs_shipment_pickup_ix"),
            BTreeIndex(
                fields=["next_poll_at"], name="acs_shipment_next_poll_ix"
            ),
        ]

    def __str__(self) -> str:
        if not self.voucher_no:
            return gettext(
                "ACS shipment, voucher pending (order %(order)s)"
            ) % {"order": self.order_id}
        return gettext("ACS shipment %(voucher)s (order %(order)s)") % {
            "voucher": self.voucher_no,
            "order": self.order_id,
        }

    @property
    def is_back_in_store(self) -> bool:
        """Whether ACS says that the store has the returned parcel."""
        return all(
            getattr(self, field) == value
            for field, value in BACK_IN_STORE.items()
        )

    @property
    def standing_number(self) -> str | None:
        """The number of the voucher this shipment travels under: ``None``
        before there is one, and once it is canceled. A cancel leaves
        ``voucher_no`` on the row, where staff find it."""
        if self.shipment_state == AcsShipmentState.CANCELED:
            return None
        return self.voucher_no or None

    @property
    def is_active(self) -> bool:
        """Return True when the shipment has not yet reached terminal state."""
        return self.shipment_state not in TERMINAL_STATES
