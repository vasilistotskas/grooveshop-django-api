from django.contrib import admin

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from order.models.invoice import InvoiceCounter


@admin.register(InvoiceCounter)
class InvoiceCounterAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    """Per-year sequential invoice counter.

    Editable by superusers only — bumping ``next_number`` is an ops
    action (e.g. reserving ``INV-2026-000001..100`` for legacy imports).
    Regular staff should never touch it; a wrong value corrupts the
    sequence across all future invoices that year.
    """

    list_display = ("year", "next_number")
    ordering = ("-year",)
    readonly_fields = ()
