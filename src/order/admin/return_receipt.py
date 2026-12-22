from django import urls
from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    DropdownFilter,
    RangeDateFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from admin.displays import change_link
from admin.responses import hx_redirect
from order.admin.order import OrderAdmin
from order.admin.variants import MYDATA_STATUS_VARIANT
from order.models.invoice import MyDataStatus
from order.models.order import Order
from order.models.return_receipt import ReturnReceipt
from order.tasks.returns import cancel_mydata_return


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
    refused, and asks again for a movement it did not close. "Cancel in
    myDATA" on its own page is for one issued in error.
    """

    actions_detail = ["cancel_in_mydata"]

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
        "mydata_cancellation_mark",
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
                    "mydata_cancellation_mark",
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
            label=_("View in myDATA"),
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
        if obj.mydata_status == MyDataStatus.CONFIRMED:
            return "open", _("Open")
        # Not registered, or canceled: there is no movement to close.
        return None

    def has_cancel_in_mydata_permission(self, request, object_id=None) -> bool:
        """Who may cancel a return receipt in myDATA: the rule of the credit
        document's own cancel
        (``RetailCreditAdmin.has_cancel_in_mydata_permission``)."""
        return request.user.has_perm(
            "order.change_returnreceipt"
        ) and OrderAdmin._issues_receipts(request)

    @action(
        description=_("Cancel in myDATA (issued in error)"),
        variant=ActionVariant.DANGER,
        icon="cancel",
        permissions=["cancel_in_mydata"],
        dialog=ActionDialog(
            title=_("Cancel the return receipt in myDATA"),
            description=_(
                "Cancels this return receipt at AADE. It cannot be undone. "
                "Only for one issued in error. You can then record the "
                "returned parcel again."
            ),
        ),
    )
    def cancel_in_mydata(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Schedule a ``CancelInvoice`` for this return receipt's MARK, one
        at a time like a credit document's."""
        change_url = urls.reverse(
            "admin:order_returnreceipt_change", args=[object_id]
        )
        receipt = ReturnReceipt.objects.filter(pk=object_id).first()
        if receipt is None:
            messages.error(request, _("Return receipt not found."))
            return hx_redirect(change_url)
        if receipt.mydata_status == MyDataStatus.CANCELED:
            messages.warning(
                request,
                _("Return receipt %(number)s is already canceled in myDATA.")
                % {"number": receipt.return_number},
            )
            return hx_redirect(change_url)
        if not receipt.mydata_mark:
            messages.warning(
                request,
                _(
                    "Return receipt %(number)s has no myDATA MARK - nothing "
                    "to cancel."
                )
                % {"number": receipt.return_number},
            )
            return hx_redirect(change_url)

        cancel_mydata_return.delay(receipt.pk)
        messages.success(
            request,
            _(
                "Scheduled myDATA cancellation for return receipt "
                "%(number)s (MARK %(mark)s)."
            )
            % {"number": receipt.return_number, "mark": receipt.mydata_mark},
        )
        return hx_redirect(change_url)
