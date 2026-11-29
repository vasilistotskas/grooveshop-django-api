from django.contrib import admin

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from order.models.retail_credit import CreditCounter


@admin.register(CreditCounter)
class CreditCounterAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    """Per-year sequential counter of the retail credit documents.

    Superusers only, like the receipts' counter: a wrong ``next_number``
    leaves a gap in the series AADE requires to be gapless.
    """

    list_display = ("year", "next_number")
    ordering = ("-year",)
    readonly_fields = ()
