"""The admin of a server-side event log (``ga4_mp``, ``google_ads_dm``): one
row per paid order, read-only, for superusers, with the order's id as the
search."""

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin


class OrderEventLogAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    list_display = (
        "order",
        "status",
        "skip_reason",
        "http_status",
        "created_at",
    )
    list_filter = ("status", "skip_reason", "created_at")
    search_fields = ("order__id",)
    list_select_related = ("order",)
    date_hierarchy = "created_at"
    list_per_page = 50
    readonly_fields = (
        "order",
        "status",
        "skip_reason",
        "http_status",
        "error_message",
        "payload",
        "created_at",
        "updated_at",
    )
    ordering = ("-created_at",)

    def has_add_permission(self, request):  # type: ignore[override]
        return False

    def has_change_permission(self, request, obj=None):  # type: ignore[override]
        return False

    def has_delete_permission(self, request, obj=None):  # type: ignore[override]
        # A deleted row would let the order's purchase be sent again; the
        # scheduled purge is what removes rows.
        return False
