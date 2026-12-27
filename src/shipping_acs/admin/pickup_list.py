"""The admins of the ACS pickup lists and their issue attempts."""

from __future__ import annotations

from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    RangeDateFilter,
)

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from shipping_acs.models import (
    AcsPickupList,
    AcsPickupListRun,
)


@admin.register(AcsPickupList)
class AcsPickupListAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    staff_actor_fields = ("issued_by",)
    list_display = (
        "pickup_list_no",
        "issued_at",
        "voucher_count",
        "issued_by",
    )
    date_hierarchy = "created_at"
    search_fields = ("pickup_list_no",)
    readonly_fields = (
        "pickup_list_no",
        "issued_at",
        "issued_by",
        "billing_code",
        "voucher_count",
        "metadata",
        "created_at",
        "updated_at",
    )
    # Shown read-only as ``issued_by``.
    exclude = ("issued_by_id",)

    def has_add_permission(self, request):
        return False  # ACS issues it (``services.pickup_lists``).


@admin.register(AcsPickupListRun)
class AcsPickupListRunAdmin(BaseModelAdmin):
    """Every attempt to issue a pickup list and how it ended.

    Readable by the store staff who press "Issue ACS pickup list now":
    the rows hold voucher numbers and ACS's message, nothing personal.
    """

    staff_actor_fields = ("issued_by",)
    list_display = (
        "pickup_date",
        "started_at",
        "outcome",
        "candidate_count",
        "pickup_list",
        "issued_by",
    )
    date_hierarchy = "pickup_date"
    list_filter = ("outcome", ("pickup_date", RangeDateFilter))
    search_fields = (
        "pickup_list__pickup_list_no",
        "acs_message",
        "error_message",
    )
    list_select_related = ("pickup_list",)
    readonly_fields = (
        "pickup_date",
        "started_at",
        "outcome",
        "candidate_vouchers",
        "unprinted_vouchers_acs",
        "unprinted_vouchers_local",
        "acs_message",
        "error_message",
        "pickup_list",
        "issued_by",
        "created_at",
        "updated_at",
    )
    exclude = ("issued_by_id",)

    @admin.display(description=_("Candidates"))
    def candidate_count(self, obj: AcsPickupListRun) -> int:
        return len(obj.candidate_vouchers or [])

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
