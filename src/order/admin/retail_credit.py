from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    RangeDateFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from admin.displays import (
    change_link,
    money,
)
from admin.responses import hx_redirect
from order.accounting.cancel_claim import replaced_receipt
from order.admin.document_urls import _credit_download_url
from order.admin.order import OrderAdmin
from order.admin.variants import MYDATA_STATUS_VARIANT
from order.models.invoice import MyDataStatus
from order.models.order import Order
from order.models.retail_credit import RetailCredit
from order.tasks.mydata import cancel_mydata_credit


@admin.register(RetailCredit)
class RetailCreditAdmin(BaseModelAdmin):
    """Read-only register of retail credit documents (myDATA 11.4).

    Like the receipts, a credit document is a tax record: browse, search
    and download only. ``OrderAdmin``'s "Issue credit documents" resubmits
    one AADE has not registered; the "Cancel in myDATA" action on a credit's own page is
    for a document issued in error, one credit at a time.
    """

    list_display = (
        "credit_number",
        "order_link",
        "reason",
        "issue_date",
        "total_display",
        "document_badge",
        "mydata_status_label",
    )
    list_filter = (
        ("issue_date", RangeDateFilter),
        "reason",
        "mydata_status",
    )
    search_fields = (
        "credit_number",
        "order__id",
        "order__email",
        "mydata_mark",
        "mydata_uid",
    )
    ordering = ("-issue_date", "-credit_number")
    date_hierarchy = "issue_date"
    list_select_related = ("order",)
    actions_detail = ["cancel_in_mydata"]

    readonly_fields = (
        "credit_number",
        "issue_date",
        "order_link",
        "invoice",
        "reason",
        "refund",
        "document_badge",
        "subtotal",
        "total_vat",
        "total",
        "currency",
        "vat_breakdown",
        "created_at",
        "updated_at",
        "mydata_status",
        "mydata_invoice_type",
        "mydata_series",
        "mydata_aa",
        "mydata_uid",
        "mydata_mark",
        "mydata_qr_url",
        "mydata_authentication_code",
        "mydata_cancellation_mark",
        "mydata_error_code",
        "mydata_error_message",
        "mydata_submitted_at",
        "mydata_confirmed_at",
    )
    fieldsets = (
        (
            _("Credit document"),
            {
                "fields": (
                    "credit_number",
                    "issue_date",
                    "order_link",
                    "invoice",
                    "reason",
                    "refund",
                    "document_badge",
                    "created_at",
                    "updated_at",
                )
            },
        ),
        (
            _("Totals"),
            {
                "fields": (
                    "subtotal",
                    "total_vat",
                    "total",
                    "currency",
                    "vat_breakdown",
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
                    "mydata_qr_url",
                    "mydata_authentication_code",
                    "mydata_cancellation_mark",
                    "mydata_error_code",
                    "mydata_error_message",
                    "mydata_submitted_at",
                    "mydata_confirmed_at",
                ),
                "classes": ("collapse",),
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

    @admin.display(description=_("Total"))
    def total_display(self, obj):
        return money(obj.total.amount)

    @admin.display(description=_("Document"))
    def document_badge(self, obj):
        if not obj.has_document():
            return _("Pending")
        return format_html(
            '<a href="{url}" target="_blank" rel="noopener">{label}</a>',
            url=_credit_download_url(obj) or "",
            label=_("Download"),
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

    def has_cancel_in_mydata_permission(self, request, object_id=None) -> bool:
        """Who may cancel a credit document in myDATA: whoever holds the
        store's permission to change credit documents, and only where the
        platform issues the store's documents (``MyDataConfig.is_ready``),
        as for the order's "Cancel receipt in myDATA". Not ``change``
        itself: this register refuses that to everyone, so a tax record is
        never edited here. Whether the credit can be canceled is answered
        by the action itself, with a message: a permission that failed on
        it would answer a click with a bare 403 instead."""
        return request.user.has_perm(
            "order.change_retailcredit"
        ) and OrderAdmin._issues_receipts(request)

    @action(
        description=_("Cancel in myDATA (issued in error)"),
        variant=ActionVariant.DANGER,
        icon="cancel",
        permissions=["cancel_in_mydata"],
        dialog=ActionDialog(
            title=_("Cancel the credit document in myDATA"),
            description=_(
                "Cancels this credit document at AADE. It cannot be "
                "undone. Only for a document issued in error and never "
                "used."
            ),
        ),
    )
    def cancel_in_mydata(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Schedule a ``CancelInvoice`` for this credit's MARK. One credit
        at a time: a cancellation at AADE cannot be undone, so no filter
        or selection can ever cancel a batch."""
        change_url = reverse(
            "admin:order_retailcredit_change", args=[object_id]
        )
        credit = RetailCredit.objects.filter(pk=object_id).first()
        if credit is None:
            messages.error(request, _("Credit document not found."))
            return hx_redirect(change_url)
        if not credit.mydata_mark:
            messages.warning(
                request,
                _(
                    "Credit document %(number)s has no myDATA MARK "
                    "- nothing to cancel."
                )
                % {"number": credit.credit_number},
            )
            return hx_redirect(change_url)
        if credit.mydata_status == MyDataStatus.CANCELED:
            messages.warning(
                request,
                _("Credit document %(number)s is already canceled in myDATA.")
                % {"number": credit.credit_number},
            )
            return hx_redirect(change_url)

        if (replaced := replaced_receipt(credit)) is not None:
            messages.warning(
                request,
                _(
                    "Credit document %(number)s cannot be canceled: the sale "
                    "of receipt %(receipt)s was put back with a new receipt, "
                    "and the two would then be in force together."
                )
                % {
                    "number": credit.credit_number,
                    "receipt": replaced.invoice_number,
                },
            )
            return hx_redirect(change_url)

        cancel_mydata_credit.delay(credit.pk)
        messages.success(
            request,
            _(
                "Scheduled myDATA cancellation for credit document "
                "%(number)s (MARK %(mark)s)."
            )
            % {"number": credit.credit_number, "mark": credit.mydata_mark},
        )
        return hx_redirect(change_url)
