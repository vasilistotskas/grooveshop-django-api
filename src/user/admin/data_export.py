"""The data-export request admin."""

from django.contrib import admin
from unfold.contrib.filters.admin import (
    RangeDateTimeFilter,
)

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from user.models.data_export import UserDataExport


@admin.register(UserDataExport)
class UserDataExportAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    """Read-only ledger of GDPR data-export requests."""

    list_display = (
        "user",
        "status",
        "file_size",
        "expires_at",
        "created_at",
    )
    date_hierarchy = "created_at"
    list_filter = (
        "status",
        ("created_at", RangeDateTimeFilter),
        ("expires_at", RangeDateTimeFilter),
    )
    search_fields = ("user__email", "user__username")
    readonly_fields = (
        "user",
        "status",
        "file_path",
        "file_size",
        "expires_at",
        "error_message",
        "created_at",
        "updated_at",
        "uuid",
    )
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False
