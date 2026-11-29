from django.contrib import admin
from unfold.contrib.filters.admin import (
    RangeDateTimeFilter,
)

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from order.models.viva_webhook_event import VivaWebhookEvent


@admin.register(VivaWebhookEvent)
class VivaWebhookEventAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    """Read-only audit trail of Viva Wallet webhook deliveries."""

    list_display = (
        "transaction_id",
        "event_type_id",
        "outcome",
        "order",
        "order_code",
        "status_id",
        "received_at",
    )
    date_hierarchy = "received_at"
    list_filter = (
        "event_type_id",
        "outcome",
        ("received_at", RangeDateTimeFilter),
    )
    search_fields = ("transaction_id", "order_code", "order__id")
    ordering = ("-received_at",)
    readonly_fields = (
        "transaction_id",
        "event_type_id",
        "order",
        "order_code",
        "status_id",
        "outcome",
        "received_at",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False
