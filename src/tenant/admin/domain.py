"""The store domain admin."""

from __future__ import annotations

from django import db
from django.contrib import admin

from admin.base import BaseModelAdmin
from tenant.models import (
    TenantDomain,
)


@admin.register(TenantDomain)
class TenantDomainAdmin(BaseModelAdmin):
    list_display = ["domain", "tenant", "is_primary"]
    list_filter = ["is_primary"]
    search_fields = ["domain"]

    def has_module_permission(self, request):
        return db.connection.schema_name == "public"
