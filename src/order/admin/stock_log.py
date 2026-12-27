from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    RangeDateTimeFilter,
)
from unfold.decorators import display

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from order.models.stock_log import StockLog


@admin.register(StockLog)
class StockLogAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    prefetch_translations = ("product__translations",)
    list_display = (
        "product",
        "operation_type",
        "stock_change",
        "order",
        "actor",
        "created_at",
    )
    list_filter = (
        "operation_type",
        ("created_at", RangeDateTimeFilter),
        "product__category",
    )
    search_fields = (
        "product__translations__name",
        "product__sku",
        "order__id",
        "reason",
    )
    readonly_fields = (
        "product",
        "operation_type",
        "quantity_delta",
        "stock_before",
        "stock_after",
        "order",
        "order_item",
        "reason_display",
        "actor",
        "created_at",
    )

    def has_add_permission(self, request):
        # The record is written by what it records, never by hand: every
        # field of it is read-only.
        return False

    # Shown read-only as ``reason_display`` and ``actor``; a log row is
    # never edited.
    exclude = ("reason", "reason_code", "performed_by", "performed_by_staff_id")
    date_hierarchy = "created_at"
    list_select_related = ("product", "order", "performed_by")
    staff_actor_fields = ("performed_by_staff",)

    @display(description=_("Stock Change"), ordering="stock_after")
    def stock_change(self, obj):
        return (
            f"{obj.stock_before} → {obj.stock_after} ({obj.quantity_delta:+d})"
        )
