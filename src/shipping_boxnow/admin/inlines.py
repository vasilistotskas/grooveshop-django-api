"""The BOX NOW inlines: the parcel event history and the order's own delivery fields."""

import logging

from django.utils.translation import gettext_lazy as _
from unfold.admin import StackedInline, TabularInline

from shipping.admin_locks import DestinationLockedForm
from shipping_boxnow.models import (
    BoxNowParcelEvent,
    BoxNowShipment,
)

logger = logging.getLogger(__name__)


class BoxNowParcelEventInline(TabularInline):
    model = BoxNowParcelEvent
    extra = 0
    can_delete = False
    per_page = 15
    fields = (
        "event_time",
        "event_type",
        "parcel_state",
        "display_name",
        "postal_code",
        "additional_information",
        "received_at",
    )
    readonly_fields = fields
    ordering = ("-event_time",)
    tab = True

    def has_add_permission(self, request, obj=None):
        return False


class BoxNowShipmentOrderInline(StackedInline):
    """Inline for the OneToOne ``BoxNowShipment`` on the Order change page.

    Why this is here and not on ``BoxNowShipmentAdmin``:
        Admins handling support tickets land on the Order page first.
        Showing the BoxNow voucher / locker / parcel state inline saves
        them an extra navigation hop and makes the stage-testing
        workflow (manually setting ``locker_external_id`` to ``4`` per
        BoxNow's email) one click away.

    Locker is editable (stage workaround); ``parcel_id``,
    ``delivery_request_id``, and ``parcel_state`` are managed by the
    Celery task / webhook handler and stay read-only.
    """

    model = BoxNowShipment
    form = DestinationLockedForm
    extra = 0
    can_delete = False
    max_num = 1
    tab = True
    verbose_name = _("BoxNow Shipment")
    verbose_name_plural = _("BoxNow Shipment")

    fieldsets = (
        (
            _("BoxNow Identifiers"),
            {
                "fields": (
                    "parcel_id",
                    "delivery_request_id",
                    "parcel_state",
                    "last_event_at",
                ),
            },
        ),
        (
            _("Locker"),
            {
                "fields": (
                    "locker_external_id",
                    "locker",
                    "compartment_size",
                    "weight_grams",
                ),
                "description": _(
                    "Set ``Locker External ID`` to ``4`` for stage "
                    "testing per BoxNow's onboarding email."
                ),
            },
        ),
        (
            _("Payment & Returns"),
            {
                "fields": (
                    "payment_mode",
                    "amount_to_be_collected",
                    "allow_return",
                ),
                "classes": ("collapse",),
            },
        ),
    )
    readonly_fields = (
        "parcel_id",
        "delivery_request_id",
        "parcel_state",
        "last_event_at",
    )

    def has_add_permission(self, request, obj=None):
        # The shipment row is created at order-creation time by
        # CheckoutService — admins should never spawn one manually.
        return False
