from django.contrib import admin

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from order.models.return_receipt import ReturnCounter


@admin.register(ReturnCounter)
class ReturnCounterAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    """Per-year sequential counter of the return receipts.

    Superusers only, like the receipts' counter: a wrong ``next_number``
    leaves a gap in the series AADE requires to be gapless.
    """

    list_display = ("year", "next_number")
    ordering = ("-year",)
    readonly_fields = ()
