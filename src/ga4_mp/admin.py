from django.contrib import admin

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from ga4_mp.models import Ga4MpEventLog


@admin.register(Ga4MpEventLog)
class Ga4MpEventLogAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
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
