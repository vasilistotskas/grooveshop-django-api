from django.contrib import admin
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    DropdownFilter,
    RangeDateFilter,
)
from unfold.decorators import display

from admin.base import BaseModelAdmin
from admin.displays import (
    change_link,
    money,
)
from order.admin.document_urls import _invoice_download_url
from order.admin.variants import MYDATA_STATUS_VARIANT
from order.models.invoice import Invoice
from order.models.order import Order


class HasDocumentFilter(DropdownFilter):
    title = _("Has PDF")
    parameter_name = "has_document"

    def lookups(self, request, model_admin):
        return [
            ("yes", _("Rendered")),
            ("no", _("Pending render")),
        ]

    def queryset(self, request, queryset):
        match self.value():
            case "yes":
                return queryset.exclude(document_file="").exclude(
                    document_file__isnull=True
                )
            case "no":
                return queryset.filter(document_file="") | queryset.filter(
                    document_file__isnull=True
                )
            case _:
                return queryset


@admin.register(Invoice)
class InvoiceAdmin(BaseModelAdmin):
    """Read-only archive of rendered invoices.

    Greek tax law allows no edits to an issued invoice and no gaps in
    the register, so this admin browses, searches and downloads only —
    nobody deletes here, superusers included: a deleted row is a gap.
    ``OrderAdmin``'s "Issue receipt (myDATA)" creates one; its
    "Regenerate receipt" re-renders the PDF and snapshots of an existing
    receipt in place, keeping the number and issue date
    (``order.accounting.invoicing.generate_invoice(force=True)``), and never creates
    one.
    """

    list_display = (
        "invoice_number",
        "order_link",
        "issue_date",
        "total_display",
        "currency",
        "document_badge",
        "mydata_status_label",
    )
    list_filter = (
        # ``Invoice.issue_date`` is a ``DateField`` (no time
        # component) — ``RangeDateTimeFilter`` raises TypeError on
        # DateField, hence the Date-only variant here.
        ("issue_date", RangeDateFilter),
        HasDocumentFilter,
        "mydata_status",
    )
    search_fields = (
        "invoice_number",
        "order__id",
        "order__email",
        "order__first_name",
        "order__last_name",
        "mydata_mark",
        "mydata_uid",
    )
    ordering = ("-issue_date", "-invoice_number")
    date_hierarchy = "issue_date"
    list_select_related = ("order",)

    readonly_fields = (
        "invoice_number",
        "issue_date",
        "order_link",
        "document_badge",
        "subtotal",
        "total_vat",
        "total",
        "currency",
        "vat_breakdown",
        "seller_snapshot",
        "buyer_snapshot",
        "created_at",
        "updated_at",
        # myDATA identifiers + status — populated by the submission
        # pipeline only; never edited by hand (edits would break the
        # legal paper trail).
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
            _("Invoice"),
            {
                "fields": (
                    "invoice_number",
                    "issue_date",
                    "order_link",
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
            _("Snapshots"),
            {
                "fields": ("seller_snapshot", "buyer_snapshot"),
                "classes": ("collapse",),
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
                "description": _(
                    "Populated by the automated submission pipeline. "
                    "Read-only — edit master data "
                    "(seller / buyer) and use the Order admin's 'Send to "
                    "myDATA' action to regenerate. VAT rates are fixed on "
                    "each order line at checkout and do not follow later "
                    "catalogue edits."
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
        if not obj.order_id:
            return "—"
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
            url=_invoice_download_url(obj) or "",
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
