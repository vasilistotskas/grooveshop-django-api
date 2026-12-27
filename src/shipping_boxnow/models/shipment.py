from typing import ClassVar

from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from djmoney.models.fields import MoneyField
from djmoney.money import Money

from core.fields.url import WebURLField
from core.history import ChangeOnlyHistoricalRecords
from core.models import TimeStampMixinModel, UUIDModel
from shipping.querysets import ShipmentManager
from shipping_boxnow.enum.compartment_size import BoxNowCompartmentSize
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.enum.payment_mode import BoxNowPaymentMode
from tenant.staff_actors import history_user_getter, history_user_setter
lazy from shipping_boxnow.models.parcel_event import BoxNowParcelEvent

TERMINAL_STATES = frozenset(
    {
        BoxNowParcelState.DELIVERED,
        BoxNowParcelState.CANCELED,
        BoxNowParcelState.RETURNED,
        BoxNowParcelState.EXPIRED,
        BoxNowParcelState.LOST,
        BoxNowParcelState.MISSING,
    }
)


class BoxNowShipment(UUIDModel, TimeStampMixinModel):
    """
    One-to-one record linking an Order to a BoxNow delivery request.

    Created with ``parcel_state=PENDING_CREATION`` at order creation
    time.  After the Celery task calls the BoxNow API successfully,
    ``delivery_request_id`` and ``parcel_id`` are populated and
    ``Order.tracking_number`` is updated.

    ``locker_external_id`` is denormalised so that hard-deleting a
    ``BoxNowLocker`` row never orphans the shipment record.
    """

    id = models.BigAutoField(primary_key=True)

    order = models.OneToOneField(
        "order.Order",
        on_delete=models.CASCADE,
        related_name="boxnow_shipment",
        verbose_name=_("Order"),
    )
    locker = models.ForeignKey(
        "shipping_boxnow.BoxNowLocker",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="shipments",
        verbose_name=_("Locker"),
    )

    # ── BoxNow identifiers ─────────────────────────────────────────
    # null=True (not blank=""): Postgres treats NULL as distinct in UNIQUE
    # constraints, so multiple "pending creation" rows can coexist before
    # the BoxNow API assigns real IDs. Empty strings would collide.
    delivery_request_id = models.CharField(
        _("Delivery Request ID"),
        max_length=128,
        unique=True,
        null=True,
        blank=True,
        default=None,
        help_text=_(
            "BoxNow delivery-request ID returned from POST "
            "/api/v1/delivery-requests"
        ),
    )
    parcel_id = models.CharField(
        _("Parcel ID"),
        max_length=32,
        unique=True,
        null=True,
        blank=True,
        default=None,
        help_text=_("10-digit BoxNow voucher number"),
    )
    locker_external_id = models.CharField(
        _("Locker External ID"),
        max_length=64,
        blank=True,
        default="",
        help_text=_(
            "Denormalised BoxNow APM ID — preserved even if the "
            "BoxNowLocker row is deleted"
        ),
    )

    # ── State & shipment config ────────────────────────────────────
    parcel_state = models.CharField(
        _("Parcel State"),
        max_length=30,
        choices=BoxNowParcelState.choices,
        default=BoxNowParcelState.PENDING_CREATION,
    )
    compartment_size = models.PositiveSmallIntegerField(
        _("Compartment Size"),
        choices=BoxNowCompartmentSize.choices,
        default=BoxNowCompartmentSize.SMALL,
    )
    weight_grams = models.PositiveIntegerField(
        _("Weight (grams)"),
        default=0,
    )
    payment_mode = models.CharField(
        _("Payment Mode"),
        max_length=10,
        choices=BoxNowPaymentMode.choices,
        default=BoxNowPaymentMode.PREPAID,
    )
    amount_to_be_collected = MoneyField(
        _("Amount to be Collected"),
        max_digits=11,
        decimal_places=2,
        default=Money(0, "EUR"),
        default_currency="EUR",
        help_text=_(
            "Amount collected at delivery (PoG / COD). Always 0 in Phase 1."
        ),
    )
    allow_return = models.BooleanField(
        _("Allow Return"),
        default=True,
    )

    # ── Tracking URLs / timestamps ─────────────────────────────────
    label_url = WebURLField(
        _("Label URL"),
        max_length=500,
        blank=True,
        default="",
        help_text=_("Cached BoxNow-hosted label URL if returned"),
    )
    last_event_at = models.DateTimeField(
        _("Last Event At"),
        null=True,
        blank=True,
    )
    # Cursor for the poll-based defence-in-depth sync (see
    # ``BoxNowTracking.sync_shipment_state``). BoxNow's webhook
    # delivery is partner-managed on their side (per
    # Webhook-Based Parcel Tracking Guide v1.4 §"Hook Management":
    # _"BOX NOW will assist partners in configuring their webhook"_),
    # so we periodically reconcile state from ``GET /api/v1/parcels``
    # to converge even if a webhook is lost / not yet registered /
    # delivered out of band.
    last_polled_at = models.DateTimeField(
        _("Last Polled At"),
        null=True,
        blank=True,
        help_text=_(
            "Last time we reconciled this shipment via the BoxNow REST "
            "API (defence-in-depth against missed webhooks)."
        ),
    )
    cancel_requested_at = models.DateTimeField(
        _("Cancel Requested At"),
        null=True,
        blank=True,
    )

    # ── Diagnostics ────────────────────────────────────────────────
    metadata = models.JSONField(
        _("Metadata"),
        default=dict,
        blank=True,
        help_text=_(
            "Full delivery-request response and diagnostics from BoxNow"
        ),
    )
    #: The fields that say where the parcel is delivered to: locked with
    #: the order's delivery address while the order has a live parcel
    #: (``order.edit_rules``).
    DESTINATION_FIELDS: ClassVar[tuple[str, ...]] = (
        "locker",
        "locker_external_id",
    )
    #: The paths inside ``metadata`` that hold the recipient's own data:
    #: the failed request's error, the customer's note the parcel carried,
    #: and the reason each cancellation was made with. GDPR erasure removes
    #: them (``BoxNowCarrier.erase_recipient_data``).
    PERSONAL_METADATA: ClassVar[tuple[tuple[str, ...], ...]] = (
        ("last_error",),
        ("create_request", "description"),
        ("cancellations", "*", "reason"),
    )

    # Audit trail mirrors AcsShipment.history. ``metadata``/
    # ``last_event_at``/``updated_at`` excluded so the history rows
    # focus on state-machine transitions, not high-frequency churn.
    history = ChangeOnlyHistoricalRecords(
        excluded_fields=[
            "metadata",
            "last_event_at",
            "last_polled_at",
            "updated_at",
        ],
        # A staff id, not a relation to the store's shoppers: see
        # ``tenant.staff_actors``.
        history_user_id_field=models.BigIntegerField(null=True),
        history_user_getter=history_user_getter,
        history_user_setter=history_user_setter,
    )

    objects: ShipmentManager[BoxNowShipment] = ShipmentManager()
    events: RelatedManager[BoxNowParcelEvent]
    #: What the next history row says of its save (simple-history).
    _change_reason: str

    class Meta(TypedModelMeta):
        verbose_name = _("BoxNow Shipment")
        verbose_name_plural = _("BoxNow Shipments")
        ordering = ["-created_at"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(
                fields=["parcel_state"],
                name="boxnow_shipment_state_ix",
            ),
            BTreeIndex(
                fields=["parcel_id"],
                name="boxnow_shipment_parcel_id_ix",
            ),
            BTreeIndex(
                fields=["delivery_request_id"],
                name="boxnow_shipment_req_id_ix",
            ),
            BTreeIndex(
                fields=["locker_external_id"],
                name="boxnow_shipment_locker_ext_ix",
            ),
        ]

    def __str__(self) -> str:
        if not self.parcel_id:
            return gettext(
                "BoxNow shipment, parcel pending (order %(order)s)"
            ) % {"order": self.order_id}
        return gettext("BoxNow shipment %(parcel)s (order %(order)s)") % {
            "parcel": self.parcel_id,
            "order": self.order_id,
        }

    @property
    def has_parcel(self) -> bool:
        """Whether BoxNow already holds a parcel for this shipment.

        Either identifier counts: a parcel taken over after a P410 has a
        ``parcel_id`` and no ``delivery_request_id``, because BoxNow's
        parcel listing does not carry one.
        """
        return bool(self.delivery_request_id or self.parcel_id)

    @property
    def standing_number(self) -> str | None:
        """The number of the parcel this shipment travels under: ``None``
        before there is one, and once it is canceled. A cancel leaves
        ``parcel_id`` on the row, where staff find it."""
        if self.parcel_state == BoxNowParcelState.CANCELED:
            return None
        return self.parcel_id or None

    @property
    def is_active(self) -> bool:
        """Return True if the shipment has not reached a terminal state."""
        return self.parcel_state not in TERMINAL_STATES
