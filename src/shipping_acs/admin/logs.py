"""The read-only ACS admins: API call log, tracking events and the station cache."""

from __future__ import annotations

from django.contrib import admin
from unfold.contrib.filters.admin import (
    RangeDateTimeFilter,
)

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from shipping_acs.models import (
    AcsApiCall,
    AcsStation,
    AcsTrackingEvent,
)


@admin.register(AcsApiCall)
class AcsApiCallAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    """Read-only history of every ACS call.

    Superuser only, like the other ACS audit trails: the redacted request
    and response still carry the recipient's name, address and phone.
    """

    list_display = (
        "created_at",
        "alias",
        "outcome",
        "http_status",
        "duration_ms",
        "voucher_no",
        "order_id",
    )
    date_hierarchy = "created_at"
    list_filter = (
        "alias",
        "outcome",
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("voucher_no", "reference_no", "error_message")
    readonly_fields = (
        "alias",
        "outcome",
        "http_status",
        "duration_ms",
        "error_message",
        "request_params",
        "response",
        "voucher_no",
        "order_id",
        "pickup_date",
        "reference_no",
        "created_at",
        "updated_at",
    )
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AcsTrackingEvent)
class AcsTrackingEventAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    """Read-only audit trail of the tracking checkpoints the ACS poll
    recorded (ACS has no webhook)."""

    list_display = (
        "shipment",
        "event_time",
        "checkpoint_action",
        "checkpoint_location",
        "received_at",
    )
    date_hierarchy = "event_time"
    list_filter = (
        "checkpoint_action",
        ("received_at", RangeDateTimeFilter),
    )
    search_fields = (
        "shipment__voucher_no",
        "checkpoint_action",
        "checkpoint_location",
    )
    readonly_fields = (
        "shipment",
        "event_time",
        "checkpoint_action",
        "checkpoint_location",
        "notes",
        "raw_payload",
        "received_at",
        "created_at",
        "updated_at",
    )
    ordering = ("-received_at",)

    def has_add_permission(self, request):
        return False


@admin.register(AcsStation)
class AcsStationAdmin(BaseModelAdmin):
    list_display = (
        "external_id",
        "name",
        "shop_kind",
        "city",
        "postal_code",
        "country_code",
        "is_active",
    )
    list_filter = ("shop_kind", "country_code", "is_active")
    search_fields = ("external_id", "name", "city", "postal_code")
    readonly_fields = ("last_synced_at", "created_at", "updated_at")
