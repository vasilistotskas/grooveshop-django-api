"""The inlines of the order change form."""

from django import urls
from django.contrib import admin
from django.utils import formats, timezone
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from unfold.admin import TabularInline

from admin.displays import (
    choice_label,
    money,
)
from admin.features import RETAIL_DOCUMENTS
from admin.mixins import FeatureInline
from order.admin.document_urls import (
    _credit_download_url,
    _invoice_download_url,
)
from order.admin.order_email_again import history_line
from order.admin.payment_attempts import attempt_line
from order.admin.variants import ORDER_HISTORY_CHANGE_TYPE_VARIANT
from order.communications.email_claim import NOTE_OF_EMAIL
from order.enum.payment_attempt import NOTE_OF_ATTEMPT
from order.enum.payment_transaction import PaymentTransactionKind
from order.models.history import OrderHistory
from order.models.invoice import Invoice
from order.models.item import OrderItem
from order.models.legal_acceptance import OrderLegalAcceptance
from order.models.payment_transaction import PaymentTransaction
from order.models.retail_credit import RetailCredit
from order.models.return_receipt import ReturnReceipt
from order.models.withdrawal import OrderWithdrawal


class OrderItemInline(TabularInline):
    """The lines of a placed order, as the record they are.

    A line's product, quantity and price decide ``amount_due``, the VAT
    lines the turnover report reads and the stock taken, none of which an
    edit here could follow. Checkout creates the lines; a restock
    (``OrderItem.refund``) is the one change made to them afterwards.
    """

    model = OrderItem
    extra = 0
    max_num = 0
    can_delete = False
    per_page = 15
    collapsible = True
    fields = (
        "product_display",
        "sku",
        "quantity",
        "price_display",
        "total_display",
        "refund_status",
    )
    readonly_fields = fields

    tab = True
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Product"))
    def product_display(self, obj):
        if not obj.product_id:
            return "-"
        return (
            f"{obj.product_name or _('Unnamed Product')} (ID: {obj.product_id})"
        )

    @admin.display(description=_("Unit Price"))
    def price_display(self, obj):
        return money(obj.price.amount)

    @admin.display(description=_("Total"))
    def total_display(self, obj):
        return money(obj.total_price.amount)

    @admin.display(description=_("Refund Status"))
    def refund_status(self, obj):
        # A line's "refunded" quantity is what staff put back on the shelf
        # (``OrderItem.refund``); it moves no money.
        if obj.is_refunded:
            return _("Back in stock")
        if obj.refunded_quantity > 0:
            return _("Partly back in stock")
        return ""


class OrderHistoryInline(TabularInline):
    model = OrderHistory
    extra = 0
    max_num = 20
    per_page = 15
    collapsible = True
    fields = (
        "change_type_label",
        "description_display",
        "user_display",
        "created_at",
    )
    readonly_fields = fields
    ordering = ("-created_at",)

    change_type_label = choice_label(
        "change_type",
        variants=ORDER_HISTORY_CHANGE_TYPE_VARIANT,
        description=_("Change Type"),
    )

    tab = True

    def get_queryset(self, request):
        # Don't slice here — Django's inline formset later does
        # ``qs.filter(<fk>=<parent>)`` which raises
        # ``Cannot filter a query once a slice has been taken``.
        # If perf becomes a concern for orders with very long histories,
        # introduce a paginated-inline package or a SubqueryFK trick;
        # native Django inlines don't support a "show last N" pattern.
        return super().get_queryset(request).order_by("-created_at")

    @admin.display(description=_("Description"))
    def description_display(self, obj):
        # A note's row says only that there is one.
        if obj.change_type == OrderHistory.OrderHistoryChangeType.NOTE:
            if NOTE_OF_EMAIL in obj.new_value:
                return history_line(obj.new_value, obj.created_at)
            if NOTE_OF_ATTEMPT in obj.new_value:
                return attempt_line(obj.new_value)
            return obj.new_value["note"]
        description = obj.safe_translation_getter(
            "description", any_language=True
        ) or _("No description")
        return (
            description[:100] + "..." if len(description) > 100 else description
        )

    @admin.display(description=_("Changed By"))
    def user_display(self, obj):
        if obj.user:
            return obj.user.full_name or obj.user.username
        return _("System")


class OrderLegalAcceptanceInline(TabularInline):
    """The legal texts the buyer accepted by placing the order, read-only.

    Each links to the exact version (title and body as accepted), which
    a later edit to the page does not change.
    """

    model = OrderLegalAcceptance
    extra = 0
    max_num = 0
    can_delete = False
    tab = True
    collapsible = True
    fields = ("document_link", "language", "source", "accepted_at")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("document__page")

    @admin.display(description=_("Document"))
    def document_link(self, obj):
        if not obj or not obj.pk:
            return "—"
        return format_html(
            '<a href="{url}">{title}</a> <code>{hash}</code>',
            url=urls.reverse(
                "admin:page_config_legaldocumentversion_change",
                args=[obj.document_id],
            ),
            title=obj.document.title or obj.document.page.slug,
            hash=obj.document.content_hash[:12],
        )

    @admin.display(description=_("Language"))
    def language(self, obj):
        return obj.document.language_code if obj and obj.pk else "—"


class OrderWithdrawalInline(TabularInline):
    """The withdrawal statements sent for the order, read-only: staff act
    on one from its own page."""

    model = OrderWithdrawal
    extra = 0
    max_num = 0
    can_delete = False
    tab = True
    collapsible = True
    show_change_link = True
    fields = ("submitted_at", "full_name", "items_display", "status")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return (
            super().get_queryset(request).prefetch_related("items__order_item")
        )

    @admin.display(description=_("Items"))
    def items_display(self, obj):
        return ", ".join(str(line) for line in obj.items.all())


class PaymentTransactionInline(TabularInline):
    """The order's payment ledger, read-only.

    Every charge, cash collection and refund a provider reported, which is
    where ``Order.payment_status`` and the amount still refundable come
    from. Append-only by design, so nothing here is editable.
    """

    model = PaymentTransaction
    extra = 0
    max_num = 0
    can_delete = False
    per_page = 15
    collapsible = True
    tab = True
    fields = (
        "created_at",
        "kind",
        "amount_display",
        "provider",
        "provider_reference",
        "description",
        "decision_display",
    )
    readonly_fields = fields
    ordering = ("created_at", "id")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("decision")

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Amount"))
    def amount_display(self, obj):
        return money(obj.amount.amount)

    @admin.display(description=_("Goods"))
    def decision_display(self, obj):
        """What staff decided about a lost dispute's goods, or that they
        have not yet."""
        if obj.kind != PaymentTransactionKind.CHARGEBACK:
            return ""
        decision = getattr(obj, "decision", None)
        if decision is None:
            return _("Awaiting a decision")
        outcome = (
            _("Returned or not delivered")
            if decision.goods_returned
            else _("Customer kept them")
        )
        when = formats.date_format(
            timezone.localtime(decision.decided_at), "SHORT_DATETIME_FORMAT"
        )
        return f"{outcome}, {when}"


class InvoiceInline(FeatureInline, TabularInline):
    """Single-row inline surfacing the order's retail receipt (if any).

    Archival-only — the receipt itself is immutable once rendered
    (Greek tax law: no gaps, no edits). Admins regenerate or issue it
    via the order-level detail actions on OrderAdmin.
    """

    feature = RETAIL_DOCUMENTS
    model = Invoice
    extra = 0
    max_num = 0
    can_delete = False
    show_change_link = True
    tab = True
    per_page = 15
    collapsible = True

    fields = (
        "invoice_number",
        "issue_date",
        "total_display",
        "currency",
        "document_status",
    )
    readonly_fields = (
        "invoice_number",
        "issue_date",
        "total_display",
        "currency",
        "document_status",
    )

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Total"))
    def total_display(self, obj):
        return money(obj.total.amount)

    @admin.display(description=_("Document"))
    def document_status(self, obj):
        if not obj or not obj.pk:
            return "—"
        if not obj.has_document():
            return _("Pending render")
        return format_html(
            '<a href="{url}" target="_blank" rel="noopener">{label}</a>',
            url=_invoice_download_url(obj) or "",
            label=_("Download PDF"),
        )


class ReturnReceiptInline(FeatureInline, TabularInline):
    """The return receipt of the order's parcel, if it came back
    undelivered."""

    feature = RETAIL_DOCUMENTS
    model = ReturnReceipt
    extra = 0
    max_num = 0
    can_delete = False
    show_change_link = True
    tab = True
    per_page = 15
    collapsible = True

    fields = (
        "return_number",
        "issue_date",
        "mydata_status",
        "mydata_mark",
        "mydata_error_message",
        "movement_closed_at",
        "movement_close_message",
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


class RetailCreditInline(FeatureInline, TabularInline):
    """The retail credit documents issued for the order's refunds."""

    feature = RETAIL_DOCUMENTS
    model = RetailCredit
    extra = 0
    max_num = 0
    can_delete = False
    show_change_link = True
    tab = True
    per_page = 15
    collapsible = True

    fields = (
        "credit_number",
        "reason",
        "issue_date",
        "total_display",
        "mydata_status",
        "mydata_mark",
        "document_status",
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description=_("Total"))
    def total_display(self, obj):
        return money(obj.total.amount)

    @admin.display(description=_("Document"))
    def document_status(self, obj):
        if not obj or not obj.pk or not obj.has_document():
            return "—"
        return format_html(
            '<a href="{url}" target="_blank" rel="noopener">{label}</a>',
            url=_credit_download_url(obj) or "",
            label=_("Download PDF"),
        )
