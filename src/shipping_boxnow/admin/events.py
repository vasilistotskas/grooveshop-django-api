"""The BOX NOW parcel event admin."""

import logging

from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import RangeDateTimeFilter
from unfold.decorators import display

from admin.base import BaseModelAdmin
from admin.displays import SHIPMENT_STATE_VARIANT
from admin.mixins import IsSuperuserOnlyModelAdmin
from shipping_boxnow.models import BoxNowParcelEvent

logger = logging.getLogger(__name__)


@admin.register(BoxNowParcelEvent)
class BoxNowParcelEventAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    list_display = (
        "shipment_voucher",
        "event_type",
        "parcel_state_label",
        "event_time",
        "display_name",
        "received_at",
    )
    date_hierarchy = "event_time"
    list_filter = (
        "event_type",
        "parcel_state",
        ("event_time", RangeDateTimeFilter),
    )
    search_fields = (
        "shipment__parcel_id",
        "webhook_message_id",
    )
    readonly_fields = (
        "shipment",
        "webhook_message_id",
        "event_type",
        "parcel_state",
        "event_time",
        "display_name",
        "postal_code",
        "additional_information",
        "raw_payload",
        "received_at",
        "created_at",
        "updated_at",
    )

    # All events are immutable audit records — no fieldset editing.
    fieldsets = (
        (
            _("Event"),
            {
                "fields": (
                    "shipment",
                    "webhook_message_id",
                    "event_type",
                    "parcel_state",
                    "event_time",
                    "received_at",
                ),
            },
        ),
        (
            _("Location"),
            {
                "fields": (
                    "display_name",
                    "postal_code",
                    "additional_information",
                ),
            },
        ),
        (
            _("Raw Payload"),
            {
                "fields": ("raw_payload",),
                "classes": ("collapse",),
            },
        ),
    )
    list_select_related = ["shipment"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Voucher"), ordering="shipment__parcel_id")
    def shipment_voucher(self, obj):
        parcel_id = obj.shipment.parcel_id if obj.shipment_id else "—"
        return parcel_id or "—"

    # ``parcel_state`` on the event is the raw BoxNow vocabulary string
    # (see ``BoxNowParcelEvent`` docstring) — the field has no
    # ``choices=``, so ``get_parcel_state_display()`` doesn't exist and
    # ``admin.displays.choice_label`` can't be used here. This mirrors
    # its behaviour directly: render the raw value through the shared
    # variant map, falling back to unfold's default "-" for empty rows.
    @display(description=_("Parcel State"), label=SHIPMENT_STATE_VARIANT)
    def parcel_state_label(self, obj):
        return obj.parcel_state or None
