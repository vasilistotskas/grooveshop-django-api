"""The read-only record of destroyed stores."""

from __future__ import annotations

from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.decorators import display

from admin.base import BaseModelAdmin
from tenant.admin_labels import label
from tenant.models import (
    TenantArchive,
)


@admin.register(TenantArchive)
class TenantArchiveAdmin(BaseModelAdmin):
    """Read-only erasure records for destroyed tenants.

    GDPR art. 5(2) requires the controller to be able to DEMONSTRATE
    compliance, which a row nobody can see does not achieve. Every field
    is read-only and nothing can be added or deleted here: this is the
    evidence that a store was erased, what was kept, on what basis and
    until when — editing it would defeat the point, and deleting it
    would destroy the proof while leaving the retained files behind.
    """

    list_display = [
        "schema_name",
        "tenant_name",
        "destroyed_at",
        "display_retention",
        "data_exported",
    ]
    date_hierarchy = "created_at"
    list_filter = ["data_exported", "destroyed_at"]
    search_fields = ["schema_name", "tenant_name", "destroyed_by"]
    ordering = ["-destroyed_at"]

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @display(description=_("Retention"))
    def display_retention(self, obj):
        if obj.purged_at is not None:
            return label(_("Purged"), "success", "delete_sweep")
        if obj.retention_until is None:
            return label(_("Nothing retained"), "info", "block")
        tone = "danger" if obj.retention_expired else "warning"
        return label(
            _("Until %(date)s") % {"date": obj.retention_until},
            tone,
            "gavel",
        )
