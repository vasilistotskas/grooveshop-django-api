from django.contrib import admin
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    DropdownFilter,
    RangeDateFilter,
)
from unfold.decorators import display

from admin.base import BaseModelAdmin
from admin.displays import change_link
from order.admin.variants import MYDATA_STATUS_VARIANT
from order.models.order import Order
from order.models.return_receipt import ReturnReceipt


class ReturnMovementFilter(DropdownFilter):
    """Whether myDATA closed the parcel's movement; "To check" is the rule
    behind the dashboard counter (``ReturnReceiptQuerySet.to_check``)."""

    title = _("Movement in myDATA")
    parameter_name = "movement"

    def lookups(self, request, model_admin):
        return [
            ("to_check", _("To check")),
            ("open", _("Open")),
            ("closed", _("Closed")),
        ]

    def queryset(self, request, queryset):
        match self.value():
            case "open":
                return queryset.movement_open()
            case "to_check":
                return queryset.to_check()
            case "closed":
                return queryset.filter(movement_closed_at__isnull=False)
            case _:
                return queryset


@admin.register(ReturnReceipt)
class ReturnReceiptAdmin(BaseModelAdmin):
    """Read-only register of the return receipts (myDATA 10.2).

    Like the receipts, a tax record: browse and search only.
    ``OrderAdmin``'s "Record returned parcel (myDATA)" sends again one AADE
    refused, and asks again for a movement it did not close.
    """

    list_display = (
        "return_number",
        "order_link",
        "invoice",
        "issue_date",
        "mydata_status_label",
        "movement_label",
    )
    list_filter = (
        ("issue_date", RangeDateFilter),
        "mydata_status",
        ReturnMovementFilter,
    )
    search_fields = (
        "return_number",
        "invoice__invoice_number",
        "order__id",
        "order__email",
        "mydata_mark",
        "mydata_uid",
    )
    ordering = ("-issue_date", "-return_number")
    date_hierarchy = "issue_date"
    list_select_related = ("order", "invoice")

    readonly_fields = (
        "return_number",
        "issue_date",
        "order_link",
        "invoice",
        "created_at",
        "updated_at",
        "movement_closed_at",
        "movement_close_mark",
        "movement_close_asked_at",
        "movement_close_code",
        "movement_close_message",
        "mydata_status",
        "mydata_invoice_type",
        "mydata_series",
        "mydata_aa",
        "mydata_uid",
        "mydata_mark",
        "mydata_page",
        "mydata_error_code",
        "mydata_error_message",
        "mydata_submitted_at",
        "mydata_confirmed_at",
    )
    fieldsets = (
        (
            _("Return receipt"),
            {
                "fields": (
                    "return_number",
                    "issue_date",
                    "order_link",
                    "invoice",
                    "created_at",
                    "updated_at",
                )
            },
        ),
        (
            _("Movement in myDATA"),
            {
                "fields": (
                    "movement_closed_at",
                    "movement_close_mark",
                    "movement_close_asked_at",
                    "movement_close_code",
                    "movement_close_message",
                )
            },
        ),
        (
            _("myDATA (AADE)"),
            {
                "fields": (
                    "mydata_status",
                    "mydata_invoice_type",
                    "mydata_series",
                    "mydata_aa",
                    "mydata_uid",
                    "mydata_mark",
                    "mydata_page",
                    "mydata_error_code",
                    "mydata_error_message",
                    "mydata_submitted_at",
                    "mydata_confirmed_at",
                ),
            },
        ),
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Order"))
    def order_link(self, obj):
        return change_link(
            self.admin_site, Order, obj.order_id, f"#{obj.order_id}"
        )

    @admin.display(description=_("Document in myDATA"))
    def mydata_page(self, obj):
        if not obj.mydata_qr_url:
            return "—"
        return format_html(
            '<a href="{url}" target="_blank" rel="noopener">{label}</a>',
            url=obj.mydata_qr_url,
            label=_("Open"),
        )

    @display(
        description=_("myDATA"),
        label=MYDATA_STATUS_VARIANT,
        ordering="mydata_status",
    )
    def mydata_status_label(self, obj):
        label = obj.get_mydata_status_display()
        if obj.mydata_mark:
            label = f"{label} (#{obj.mydata_mark})"
        return obj.mydata_status, label

    @display(
        description=_("Movement"),
        label={"closed": "success", "open": "warning"},
        ordering="movement_closed_at",
    )
    def movement_label(self, obj):
        if obj.movement_closed_at is not None:
            return "closed", _("Closed")
        return "open", _("Open")
