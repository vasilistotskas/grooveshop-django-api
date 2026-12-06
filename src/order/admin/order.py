import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils import formats, timezone
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from djmoney.money import Money
from unfold.admin import TabularInline
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    ChoicesDropdownFilter,
    DropdownFilter,
    MultipleChoicesDropdownFilter,
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from admin.displays import (
    ORDER_SOURCE_TYPE_VARIANT,
    ORDER_STATUS_VARIANT,
    PAYMENT_STATUS_VARIANT,
    SHIPMENT_STATE_VARIANT,
    change_link,
    choice_label,
    format_dt,
    header_two_line,
    label_cell,
    money,
    relative_time,
    source_badge,
)
from admin.features import RETAIL_DOCUMENTS, Gate
from admin.filters import AcquisitionSourceFilter, RelatedDropdownFilter
from admin.mixins import FeatureInline
from admin.responses import hx_redirect
from order.accounting import credit_allocation
from order.accounting.chargebacks import (
    ChargebackDecisionError,
    decide_chargebacks,
)
from order.accounting.invoicing import (
    ReceiptNotIssuable,
    generate_invoice,
    receipt_issuable,
)
from order.accounting.taxation import breakdown_by_rate, order_vat_lines
from order.admin.document_urls import (
    _credit_download_url,
    _invoice_download_url,
)
from order.admin.forms import (
    ChargebackDecisionForm,
    ConfirmPaymentForm,
    RecordRefundOutcomeForm,
    RestockReturnedForm,
    ReturnOrderForm,
)
from order.admin.variants import (
    MYDATA_STATUS_VARIANT,
    ORDER_HISTORY_CHANGE_TYPE_VARIANT,
)
from order.checkout.attribution import source_label
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import (
    RETURN_HANDLING_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.exceptions import PaymentError, RefundOutstandingError
from order.lifecycle.follow_up import (
    follow_up_days,
    follow_up_reason,
    has_canceled_shipment,
    last_carrier_event_at,
)
from order.lifecycle.service import (
    SHIPMENT_CANCEL_PENDING_FLAG,
    SHIPMENT_CANCEL_UNANSWERED_KEY,
    OrderLifecycleService,
    shipment_cancel_wait_minutes,
)
from order.models.attribution import OrderAttribution
from order.models.history import OrderHistory
from order.models.invoice import Invoice
from order.models.item import RESTOCK_REASON_MAX_LENGTH, OrderItem
from order.models.legal_acceptance import OrderLegalAcceptance
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.models.retail_credit import RetailCredit
from order.payments.offline_settlement import OfflineSettlementService
from order.payments.payment import payment_provider_label
from order.payments.payment_hold import payment_review_orders
from order.payments.payment_ledger import (
    PaymentLedger,
)
from order.refunds import refund_reconciliation
from order.refunds.service import RefundService
from pay_way.enum.settlement import PaySettlement
from shipping.interfaces import registered_providers, shipment_relations
from shipping.services import ShippingService
from user.models import UserAccount

logger = logging.getLogger(__name__)


class OrderSourceFilter(AcquisitionSourceFilter):
    """The sources orders were attributed to at checkout."""

    model = OrderAttribution


class OrderCartSourceFilter(AcquisitionSourceFilter):
    """The sources orders' carts were started from: the order list's
    conversion by cart source."""

    title = _("Cart source")
    parameter_name = "cart_source"
    model = OrderAttribution
    source_field = "cart_source"
    type_field = "cart_source_type"
    lookup = "attribution__cart_source"


def _attribution_field(field: str, description):
    """A read-only change-form field showing one ``OrderAttribution``
    column — "-" for an order placed before attribution existed, and for
    a cart source its cart never recorded."""

    @admin.display(description=description)
    def _field(self, obj):
        attribution = getattr(obj, "attribution", None)
        if attribution is None:
            return None
        if field == "source_type":
            return attribution.get_source_type_display()
        if field == "source":
            return source_label(attribution.source, attribution.source_type)
        if field == "cart_source_type":
            return (
                attribution.get_cart_source_type_display()
                if attribution.cart_source_type
                else None
            )
        if field == "cart_source":
            return (
                source_label(
                    attribution.cart_source, attribution.cart_source_type
                )
                if attribution.cart_source_type
                else None
            )
        return getattr(attribution, field) or None

    _field.__name__ = f"attribution_{field}"
    return _field


class WholesaleOrderFilter(DropdownFilter):
    """Orders priced with a B2B customer group (the order-create paths
    stamp ``metadata["b2b_pricing"]`` whenever group pricing applied)."""

    title = _("Wholesale")
    parameter_name = "wholesale"

    def lookups(self, request, model_admin):
        return [
            ("yes", _("Wholesale-priced")),
            ("no", _("Retail-priced")),
        ]

    def queryset(self, request, queryset):
        match self.value():
            case "yes":
                return queryset.filter(metadata__has_key="b2b_pricing")
            case "no":
                return queryset.exclude(metadata__has_key="b2b_pricing")
            case _:
                return queryset


class PaymentReviewFilter(DropdownFilter):
    """Orders a provider charged for an amount that did not match, still
    PENDING and with the charge not accepted: nothing but a person decides
    them (``payment_hold.payment_review_orders``, the rule behind the
    dashboard counter)."""

    title = _("Payment review")
    parameter_name = "payment_review"

    def lookups(self, request, model_admin):
        return [("yes", _("Charge waiting for a decision"))]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(pk__in=payment_review_orders().values("pk"))
        return queryset


class RefundOwedFilter(DropdownFilter):
    """Cancelled orders whose payment was not (fully) returned.

    A cancel refunds a paid order through its provider, and a refund the
    provider refuses leaves the order cancelled with its payment still
    COMPLETED (``RefundService.refund_order`` records why in the order's
    history); a cancelled order refunded only in part still owes the
    rest. This is the worklist for refunding those by hand.
    """

    title = _("Refund")
    parameter_name = "refund_owed"

    def lookups(self, request, model_admin):
        return [("yes", _("Cancelled but still paid"))]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.refund_owed()
        return queryset


class OverchargedFilter(DropdownFilter):
    """Orders the customer paid more than the order is for, until refunds
    bring the ledger back (``OrderQuerySet.overcharged``, the rule behind
    the dashboard counter)."""

    title = _("Overcharge")
    parameter_name = "overcharged"

    def lookups(self, request, model_admin):
        return [("yes", _("Paid more than the order is for"))]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.overcharged()
        return queryset


class BooksFilter(DropdownFilter):
    """Orders whose refund books need a person: a receipt waiting for a
    refund to be settled (``metadata["receipt_deferred"]``), or refunded
    money past what the receipt could credit
    (``CreditAllocation.uncovered``). The store dashboard alerts link
    here."""

    title = _("Refund books")
    parameter_name = "books"

    def lookups(self, request, model_admin):
        return [
            ("receipt_waiting", _("Receipt waiting for a refund")),
            ("beyond_receipt", _("Beyond or short of the receipt")),
        ]

    def queryset(self, request, queryset):
        if self.value() == "receipt_waiting":
            return queryset.receipt_deferred()
        if self.value() == "beyond_receipt":
            return queryset.filter(
                pk__in=credit_allocation.uncovered_orders().values("order_id")
            )
        return queryset


class ChargebackDecisionFilter(DropdownFilter):
    """Orders that lost a dispute and still wait for staff to say whether
    the goods came back (``OrderQuerySet.awaiting_chargeback_decision``,
    the rule behind the dashboard counter)."""

    title = _("Chargeback")
    parameter_name = "chargeback"

    def lookups(self, request, model_admin):
        return [("undecided", _("Goods not yet settled"))]

    def queryset(self, request, queryset):
        if self.value() == "undecided":
            return queryset.awaiting_chargeback_decision()
        return queryset


class FollowUpFilter(DropdownFilter):
    """Orders that need follow-up (``order.lifecycle.follow_up``: waited the
    store's ``ORDER_FOLLOW_UP_DAYS``, or open behind a canceled parcel);
    the rule is ``OrderQuerySet.needing_follow_up``, the same one behind
    the badge and the dashboard counter."""

    title = _("Needs follow-up")
    parameter_name = "follow_up"

    def lookups(self, request, model_admin):
        return [("yes", _("Yes")), ("no", _("No"))]

    def queryset(self, request, queryset):
        match self.value():
            case "yes":
                return queryset.needing_follow_up()
            case "no":
                return queryset.filter(needs_follow_up=False)
            case _:
                return queryset


class RecentOrdersFilter(DropdownFilter):
    title = _("Recent Orders")
    parameter_name = "recent_orders"

    def lookups(self, request, model_admin):
        return [
            ("today", _("Today")),
            ("week", _("This Week")),
            ("month", _("This Month")),
            ("urgent", _("Urgent (24h+ Pending)")),
        ]

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == "today":
            return queryset.filter(created_at__date=now.date())
        elif self.value() == "week":
            return queryset.filter(created_at__gte=now - timedelta(days=7))
        elif self.value() == "month":
            return queryset.filter(created_at__gte=now - timedelta(days=30))
        elif self.value() == "urgent":
            return queryset.filter(
                status=OrderStatus.PENDING,
                created_at__lt=now - timedelta(hours=24),
            )
        return queryset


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
            url=reverse(
                "admin:page_config_legaldocumentversion_change",
                args=[obj.document_id],
            ),
            title=obj.document.title or obj.document.page.slug,
            hash=obj.document.content_hash[:12],
        )

    @admin.display(description=_("Language"))
    def language(self, obj):
        return obj.document.language_code if obj and obj.pk else "—"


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


# The buyer's identity for an invoice and the figures to issue it in
# timologio: the surface of the ``b2b_invoicing`` feature, on the orders
# that are invoice orders.
BILLING_FIELDS = (
    "document_type",
    "billing_company_name",
    "billing_vat_id",
    "billing_tax_office",
    "billing_activity",
    "billing_country",
    "billing_street",
    "billing_street_number",
    "billing_city",
    "billing_zipcode",
)
TIMOLOGIO_FIELDS = (
    "timologio_summary",
    "timologio_invoice_number",
    "timologio_invoice_mark",
    "timologio_credit_number",
    "timologio_credit_mark",
)


@admin.register(Order)
class OrderAdmin(BaseModelAdmin):
    # Actions a GET may run: downloads and a redirect. The voucher
    # download is not a pure read for ACS: on a cache miss
    # ``AcsService.fetch_label_bytes`` asks ACS to print the voucher and
    # stamps ``label_printed_at``. It stays a GET so the browser can
    # download the file.
    read_actions = frozenset(
        {"download_shipping_voucher", "view_customer_orders_row"}
    )

    # What an order shows of a feature that is off: only if this order (or,
    # for a filter, any order) carries its data. The figures are stamped
    # at checkout, so an order keeps showing what it was charged.
    feature_gates = (
        Gate(
            "b2b_invoicing",
            fields=(*BILLING_FIELDS, *TIMOLOGIO_FIELDS),
            filters=("document_type",),
            data=Q(document_type=OrderDocumentTypeEnum.INVOICE.value),
        ),
        Gate(
            "wholesale",
            fields=("wholesale_pricing",),
            filters=(WholesaleOrderFilter,),
            data=Q(metadata__has_key="b2b_pricing"),
        ),
        Gate(
            "promotions",
            fields=("discount_amount",),
            data=Q(discount_amount__gt=0),
        ),
        Gate(
            "loyalty",
            fields=("loyalty_discount",),
            data=Q(loyalty_discount__gt=0),
        ),
        Gate(
            "gift_cards",
            fields=("gift_card_amount",),
            data=Q(gift_card_amount__gt=0),
        ),
    )

    list_display = [
        "status_label",
        "follow_up_flag",
        "customer",
        "order_summary",
        "order_source",
        "order_cart_source",
        "payment_status_label",
        "payment_method_label",
        "shipment_state",
        "shipping_info",
        "created",
    ]
    list_filter = [
        # Multi-select: a status "group" (active, problematic, needs
        # attention) is just several statuses picked together.
        ("status", MultipleChoicesDropdownFilter),
        ("payment_status", MultipleChoicesDropdownFilter),
        "document_type",
        WholesaleOrderFilter,
        PaymentReviewFilter,
        RefundOwedFilter,
        OverchargedFilter,
        BooksFilter,
        ChargebackDecisionFilter,
        FollowUpFilter,
        RecentOrdersFilter,
        ("attribution__source_type", ChoicesDropdownFilter),
        OrderSourceFilter,
        ("attribution__cart_source_type", ChoicesDropdownFilter),
        OrderCartSourceFilter,
        ("created_at", RangeDateTimeFilter),
        ("status_updated_at", RangeDateTimeFilter),
        ("country", AutocompleteSelectFilter),
        ("region", AutocompleteSelectFilter),
        ("pay_way", RelatedDropdownFilter),
        "payment_method",
        # Filter Orders by carrier via the registry FK — denser than
        # a flat enum (shows the provider name) and the same lookup
        # support uses for ticket triage.
        ("shipping_provider", RelatedDropdownFilter),
        "shipping_kind",
        # Then each carrier's own (``admin_order_list_filters``, such as
        # the BoxNow parcel state): ``get_list_filter``.
    ]
    search_fields = [
        "id",
        "uuid",
        "email",
        "first_name",
        "last_name",
        "phone",
        "city",
        "tracking_number",
        "payment_id",
        # Then each carrier's own (``admin_order_search_fields``, such as
        # a BoxNow voucher): ``get_search_fields``.
    ]
    search_help_text = _(
        "Search by order ID, UUID, customer email/name/phone, city, "
        "tracking number, payment ID, or BoxNow voucher / locker ID."
    )
    autocomplete_fields = ["user", "country", "region", "pay_way"]
    readonly_fields = (
        "uuid",
        # Changed only through the actions below, never the form. A form
        # save wrote ``status`` straight to the row, skipping both the
        # transition table in ``OrderLifecycleService.update_order_status`` and
        # ``OrderLifecycleService.cancel_order`` — so a CANCELED picked from the
        # dropdown never restored stock (prod orders 242 and 213,
        # 2026-09-08). Every action routes through the service.
        "status",
        # Likewise: a payment is recorded by a provider event or a service
        # path (the ledger), never typed in. A form save marked an order
        # COMPLETED, or pointed it at another payment's id, with no charge
        # behind it.
        "payment_status",
        "payment_id",
        # Kept by the payment ledger (``PaymentLedger.sync_overcharge``).
        "overcharged_at",
        # What the customer owes is a record once the order is placed:
        # every payment path charges and compares a capture with the total
        # these amounts make (``calculate_order_total_amount``), and
        # nothing recomputes ``amount_due`` or the VAT lines when one
        # changes. The lines (``OrderItemInline``) and the discounts above
        # are read-only for the same reason; ``payment_method_fee`` is not
        # on the form at all.
        "shipping_price",
        "amount_due",
        # Set by the provider's reply when a payment link is opened.
        "payment_hold_expires_at",
        "follow_up_note",
        "created_at",
        "updated_at",
        "status_updated_at",
        "shipped_at",
        # Stamped at checkout; the charge/redemption already happened.
        # Editing them here would desync PromotionRedemption rows, the
        # gift-card ledger, and the amount the provider captured.
        "discount_amount",
        "loyalty_discount",
        "gift_card_amount",
        "wholesale_pricing",
        "timologio_summary",
        # Shopper-supplied analytics, recorded once at checkout.
        "attribution_source_type",
        "attribution_source",
        "attribution_cart_source_type",
        "attribution_cart_source",
        "attribution_medium",
        "attribution_campaign",
        "attribution_referrer_host",
        "attribution_landing_path",
    )

    @admin.display(description=_("Wholesale pricing"))
    def wholesale_pricing(self, obj):
        """Which B2B group priced this order — the ONLY visibility for
        the ``metadata["b2b_pricing"]`` audit stamp."""
        info = (obj.metadata or {}).get("b2b_pricing")
        if not info:
            return _("Retail (no group pricing)")
        return _(
            # The bare % would otherwise make xgettext flag this as a
            # python-format string and msgfmt hard-fail on the Greek
            # translation (whose % is followed by a non-directive).
            # xgettext:no-python-format
            "Group “{name}” — {percent}% off net"
        ).format(
            name=info.get("group_name", "?"),
            percent=info.get("discount_percent", "?"),
        )

    fieldsets = (
        (
            _("Order Information"),
            {
                "fields": (
                    "uuid",
                    "status",
                    "follow_up_note",
                    "created_at",
                    "updated_at",
                    "status_updated_at",
                    "shipped_at",
                ),
                "classes": ("tab",),
            },
        ),
        (
            _("Billing / Invoice"),
            {
                "fields": (
                    *BILLING_FIELDS,
                    "wholesale_pricing",
                    *TIMOLOGIO_FIELDS,
                ),
                "classes": ("tab",),
                "description": _(
                    "Buyer identity snapshotted for the invoice. Populated "
                    "only on INVOICE orders. The platform does not issue "
                    "invoices: issue it in AADE's timologio app from the "
                    "figures below, then record its number and MARK here "
                    "(and those of a credit invoice, if one follows)."
                ),
            },
        ),
        (
            _("Customer Information"),
            {
                "fields": (
                    "user",
                    "first_name",
                    "last_name",
                    "email",
                    "phone",
                ),
                "classes": ("tab",),
            },
        ),
        (
            _("Shipping Address"),
            {
                "fields": (
                    "country",
                    "region",
                    "city",
                    "street",
                    "street_number",
                    "address_line_2",
                    "zipcode",
                    "floor",
                    "location_type",
                ),
                "classes": ("tab",),
            },
        ),
        (
            _("Payment Information"),
            {
                "fields": (
                    "pay_way",
                    "payment_status",
                    "payment_method",
                    "payment_id",
                    "overcharged_at",
                    "payment_hold_expires_at",
                    "amount_due",
                    "discount_amount",
                    "loyalty_discount",
                    "gift_card_amount",
                ),
                "classes": ("tab",),
                "description": _(
                    "Note: Ensure all money fields use the same currency "
                    "(EUR preferred) to avoid calculation errors. "
                    "Discounts and gift-card amounts are stamped at "
                    "checkout — editing them here does NOT re-charge or "
                    "refund the customer."
                ),
            },
        ),
        (
            _("Shipping & Tracking"),
            {
                "fields": (
                    "shipping_provider",
                    "shipping_kind",
                    "shipping_price",
                    "tracking_number",
                    "shipping_carrier",
                ),
                "classes": ("tab",),
                "description": _(
                    "Shipping price currency should match item currencies "
                    "to avoid total calculation errors. Carrier-specific "
                    "voucher/tracking details are on the ACS/BoxNow "
                    "shipment tab below."
                ),
            },
        ),
        (
            _("Additional Information"),
            {
                "fields": (
                    "customer_notes",
                    "attribution_source_type",
                    "attribution_source",
                    "attribution_cart_source_type",
                    "attribution_cart_source",
                    "attribution_medium",
                    "attribution_campaign",
                    "attribution_referrer_host",
                    "attribution_landing_path",
                ),
                "classes": ("tab",),
            },
        ),
    )

    actions = [
        "mark_as_processing",
        "mark_as_shipped",
        "mark_as_delivered",
        "mark_as_completed",
        "mark_as_returned",
        "mark_as_refunded",
        "mark_as_canceled",
    ]
    # Detail header had 5 long English buttons that overflowed the
    # title bar. Group invoice + myDATA ops under one dropdown, keep
    # the shipping-voucher button top-level (it's the most-used
    # one-click op and reads cleaner with a short label).
    actions_detail = [
        "confirm_offline_payment",
        "refund_payment",
        "record_refund_outcome",
        "acknowledge_uncovered",
        "restock_returned",
        "decide_chargeback",
        "download_shipping_voucher",
        {
            "title": _("Invoicing & myDATA"),
            "icon": "receipt_long",
            "items": [
                "issue_receipt_now",
                "regenerate_invoice",
                "send_invoice_to_mydata_now",
                "issue_credit_documents_now",
                "cancel_mydata_invoice_now",
            ],
        },
    ]
    # Per-row quick actions: avoid the detail-page round-trip for the
    # two ops the support team does most (download voucher PDF, jump
    # to the customer's other orders).
    actions_row = [
        "download_shipping_voucher",
        "view_customer_orders_row",
    ]
    inlines = [
        OrderItemInline,
        PaymentTransactionInline,
        InvoiceInline,
        RetailCreditInline,
        OrderLegalAcceptanceInline,
        OrderHistoryInline,
    ]
    date_hierarchy = "created_at"
    list_select_related = [
        "user",
        "country",
        "region",
        "pay_way",
        "attribution",
    ]

    def has_add_permission(self, request):
        # An order is placed by checkout (``CheckoutService``), which prices
        # it, takes the stock, reserves the discounts and writes the VAT
        # lines. A row typed into a form has none of that behind it.
        return False

    def get_search_fields(self, request):
        # The carriers register after this class is defined, so their
        # fields are read per request.
        return [
            *super().get_search_fields(request),
            *(
                field
                for carrier in registered_providers()
                for field in carrier.admin_order_search_fields
            ),
        ]

    def get_list_filter(self, request):
        return [
            *super().get_list_filter(request),
            *(
                self.unfold_list_filter(lookup)
                for carrier in registered_providers()
                for lookup in carrier.admin_order_list_filters
            ),
        ]

    def get_inlines(self, request, obj=None):
        # The shipment inline of the order's own carrier only, so an ACS
        # order shows no BoxNow inline. An order with no provider set
        # gets none; its data lives on the order itself.
        inlines = list(super().get_inlines(request, obj))
        if obj is None:
            return inlines
        carrier = ShippingService.adapter_for_order(obj)
        inline = carrier.admin_order_inline() if carrier else None
        if inline is not None:
            inlines.append(inline)
        return inlines

    def get_queryset(self, request):
        # ``with_total_amounts()`` annotates ``items_total`` which
        # ``Order.total_price_items`` reads from ``self.__dict__``
        # to short-circuit a per-row Sum aggregation. Without this
        # annotation, every row in ``order_summary`` fired one
        # ``SUM(price*qty)`` query + one ``price_currency`` query
        # — 106 queries for 53 orders on the changelist.
        return (
            super()
            .get_queryset(request)
            .with_total_amounts()
            .with_follow_up()
            .annotate(
                item_count=Count("items"),
                total_items_quantity=Sum("items__quantity"),
            )
            .select_related(
                "user",
                "country",
                "region",
                "pay_way",
                "attribution",
                "shipping_provider",
                *shipment_relations(),
            )
        )

    status_label = choice_label(
        "status", variants=ORDER_STATUS_VARIANT, description=_("Status")
    )
    payment_status_label = choice_label(
        "payment_status",
        variants=PAYMENT_STATUS_VARIANT,
        description=_("Payment"),
    )

    @display(
        description=_("Follow-up"),
        ordering="needs_follow_up",
        label={"follow_up": "info"},
    )
    def follow_up_flag(self, obj):
        """A blue badge beside the status when the shopper has waited."""
        if not getattr(obj, "needs_follow_up", False):
            return None
        return "follow_up", _("Follow up")

    @admin.display(description=_("Follow-up"))
    def follow_up_note(self, obj):
        """Why and since when the order needs follow-up, with the
        carrier's last word on the parcel."""
        if not obj or not getattr(obj, "needs_follow_up", False):
            return "—"
        last_event = last_carrier_event_at(obj)
        carrier = format_html(
            "{}: {}",
            _("Last carrier event"),
            format_dt(last_event) if last_event else _("none yet"),
        )
        if has_canceled_shipment(obj):
            return format_html(
                "{} {}",
                _(
                    "Needs follow-up: the parcel was canceled while the "
                    "order is still open. Create a new parcel or cancel "
                    "the order."
                ),
                carrier,
            )
        since = timezone.localdate(obj.created_at) + timedelta(
            days=follow_up_days()
        )
        return format_html(
            "{} {}: {}. {}",
            _("Needs follow-up since"),
            formats.date_format(since, "SHORT_DATE_FORMAT"),
            follow_up_reason(obj),
            carrier,
        )

    # The facts an operator opens an order for, above the tabs.
    change_form_before_template = "admin/order/order_summary.html"

    def render_change_form(
        self, request, context, add=False, change=False, form_url="", obj=None
    ):
        if obj is not None:
            context["order_summary"] = self._summary(request, obj)
        return super().render_change_form(
            request, context, add, change, form_url, obj
        )

    def _summary(self, request, order) -> list[dict]:
        shipment = self.shipment_state(order)
        invoice = Invoice.objects.filter(order=order).first()
        return [
            {
                "title": _("Status"),
                "value": label_cell(
                    order.get_status_display(),
                    ORDER_STATUS_VARIANT.get(order.status, "default"),
                ),
                "footer": relative_time(order.status_updated_at),
            },
            {
                "title": _("Payment"),
                "value": label_cell(
                    order.get_payment_status_display(),
                    PAYMENT_STATUS_VARIANT.get(order.payment_status, "default"),
                ),
                "footer": self.payment_method_label(order),
            },
            {
                "title": _("Total"),
                "value": self._total(order),
                # ``get_object`` reads ``get_queryset``, which annotates it.
                "footer": ngettext(
                    "%(count)d item", "%(count)d items", order.item_count
                )
                % {"count": order.item_count},
            },
            {
                "title": _("Customer"),
                "value": change_link(
                    self.admin_site,
                    UserAccount,
                    order.user_id,
                    order.customer_full_name,
                )
                if order.user_id
                else order.customer_full_name,
                "footer": order.email,
            },
            {
                "title": _("Shipment"),
                "value": label_cell(
                    shipment[1],
                    SHIPMENT_STATE_VARIANT.get(shipment[0], "default"),
                )
                if shipment
                else "—",
                "footer": self.shipping_info(order),
            },
            self._document_card(
                order, invoice, platform_issues=self._issues_receipts(request)
            ),
        ]

    @staticmethod
    def _document_card(order, invoice, *, platform_issues: bool) -> dict:
        """The order's tax document: the receipt the platform issues, or,
        for an invoice order, the invoice staff issue in timologio. A store
        that issues its receipts outside the platform has no receipt here,
        and the card says so rather than leaving an unexplained gap."""
        if order.document_type == OrderDocumentTypeEnum.INVOICE.value:
            number = (
                order.timologio_invoice_number or order.timologio_invoice_mark
            )
            return {
                "title": _("Invoice"),
                "value": number or "—",
                "footer": _("Issued in timologio")
                if number
                else _("To be issued in timologio"),
            }
        if invoice is not None:
            return {
                "title": _("Receipt"),
                "value": invoice.invoice_number,
                "footer": label_cell(
                    invoice.get_mydata_status_display(),
                    MYDATA_STATUS_VARIANT.get(invoice.mydata_status, "default"),
                ),
            }
        return {
            "title": _("Receipt"),
            "value": "—",
            "footer": ""
            if platform_issues
            else _("Issued by the store outside the platform"),
        }

    @admin.display(description=_("To issue in timologio"))
    def timologio_summary(self, obj):
        """What staff need to issue the invoice in timologio: the buyer's
        identity and the VAT rows of the order, the figures the platform
        itself would have used (``order.accounting.taxation``)."""
        if (
            not obj
            or not obj.pk
            or obj.document_type != OrderDocumentTypeEnum.INVOICE.value
        ):
            return "—"
        address = ", ".join(
            part
            for part in (
                f"{obj.billing_street} {obj.billing_street_number}".strip(),
                f"{obj.billing_zipcode} {obj.billing_city}".strip(),
                obj.billing_country,
            )
            if part
        )
        identity = [
            (_("Company"), obj.billing_company_name),
            (_("VAT ID"), obj.billing_vat_id),
            (_("Tax office"), obj.billing_tax_office),
            (_("Business activity"), obj.billing_activity),
            (_("Address"), address),
            (_("Email"), obj.email),
        ]
        try:
            rows = breakdown_by_rate(order_vat_lines(obj))
        except ValueError:
            rows = []
        total = sum((Decimal(r["gross"]) for r in rows), Decimal(0))
        return format_html(
            "{}{}<div><strong>{}:</strong> {}</div>",
            format_html_join(
                "",
                "<div><strong>{}:</strong> {}</div>",
                ((label, value or "—") for label, value in identity),
            ),
            format_html_join(
                "",
                "<div>{}%: {} {} + {} {} = {} {}</div>",
                (
                    (
                        Decimal(r["rate"]).normalize(),
                        _("net"),
                        r["subtotal"],
                        _("VAT"),
                        r["vat"],
                        r["gross"],
                        obj.amount_due.currency.code,
                    )
                    for r in rows
                ),
            ),
            _("Total"),
            f"{total} {obj.amount_due.currency.code}",
        )

    attribution_source_type = _attribution_field(
        "source_type", _("Source type")
    )
    attribution_source = _attribution_field("source", _("Order source"))
    attribution_cart_source_type = _attribution_field(
        "cart_source_type", _("Cart source type")
    )
    attribution_cart_source = _attribution_field(
        "cart_source", _("Cart source")
    )
    attribution_medium = _attribution_field("medium", _("Traffic medium"))
    attribution_campaign = _attribution_field("campaign", _("Campaign name"))
    attribution_referrer_host = _attribution_field(
        "referrer_host", _("Referrer host")
    )
    attribution_landing_path = _attribution_field(
        "landing_path", _("Landing page")
    )

    @display(description=_("Payment Method"), ordering="pay_way__provider_code")
    def payment_method_label(self, obj):
        """The PSP when the pay way charges through one, else the
        method the shopper picked (cash on delivery has no PSP).
        ``pay_way`` is select_related and both names are in memory, so
        the column costs no query."""
        provider_code = obj.pay_way.provider_code if obj.pay_way_id else ""
        return (
            payment_provider_label(provider_code)
            or obj.get_pay_way_key_display()
            or None
        )

    @display(
        description=_("Order source"),
        label=ORDER_SOURCE_TYPE_VARIANT,
        ordering="attribution__source",
    )
    def order_source(self, obj):
        attribution = getattr(obj, "attribution", None)
        if attribution is None:
            return None
        return source_badge(attribution.source_type, attribution.source)

    @display(
        description=_("Cart source"),
        label=ORDER_SOURCE_TYPE_VARIANT,
        ordering="attribution__cart_source",
    )
    def order_cart_source(self, obj):
        attribution = getattr(obj, "attribution", None)
        if attribution is None or not attribution.cart_source_type:
            return None
        return source_badge(
            attribution.cart_source_type, attribution.cart_source
        )

    @display(description=_("Customer"), header=True, ordering="last_name")
    def customer(self, obj):
        return header_two_line(obj.customer_full_name, obj.email)

    @staticmethod
    def _total(obj) -> str:
        try:
            # Post-discount figure — what the customer actually owes.
            return money(obj.calculate_order_total_amount().amount)
        except ValueError:
            return _(
                "items %(items)s + shipping %(shipping)s (currency mismatch)"
            ) % {
                "items": money(obj.total_price_items.amount),
                "shipping": money(obj.total_price_extra.amount),
            }

    @display(description=_("Order"), ordering="created_at")
    def order_summary(self, obj):
        item_count = getattr(obj, "item_count", 0)
        total_qty = getattr(obj, "total_items_quantity", 0) or 0
        return ngettext(
            "%(count)s item, qty %(qty)s — %(total)s",
            "%(count)s items, qty %(qty)s — %(total)s",
            item_count,
        ) % {"count": item_count, "qty": total_qty, "total": self._total(obj)}

    @display(description=_("Shipment"), label=SHIPMENT_STATE_VARIANT)
    def shipment_state(self, obj):
        """The state of the order's shipment, as its carrier labels it."""
        carrier = ShippingService.adapter_for_order(obj)
        if carrier is None:
            return None
        shipment = carrier.shipment_for_order(obj)
        if shipment is None:
            return None
        return carrier.shipment_state(shipment)

    @display(description=_("Shipping"), ordering="tracking_number")
    def shipping_info(self, obj):
        if obj.tracking_number:
            carrier = obj.shipping_carrier or _("Unknown carrier")
            return f"{obj.tracking_number} · {carrier} · {obj.city}"
        return f"{_('No tracking')} · {obj.city}"

    @display(description=_("Created"), ordering="created_at")
    def created(self, obj):
        return f"{format_dt(obj.created_at)} ({relative_time(obj.created_at)})"

    @action(
        description=_("Mark selected orders as processing"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="play_arrow",
    )
    def mark_as_processing(self, request, queryset):
        self._bulk_update_status(
            request,
            queryset,
            OrderStatus.PROCESSING,
            _("Order %(order_id)s marked as processing"),
        )

    @action(
        description=_("Mark selected orders as shipped"),
        permissions=["change"],
        variant=ActionVariant.INFO,
        icon="local_shipping",
    )
    def mark_as_shipped(self, request, queryset):
        self._bulk_update_status(
            request,
            queryset,
            OrderStatus.SHIPPED,
            _("Order %(order_id)s marked as shipped"),
        )

    @action(
        description=_("Mark selected orders as delivered"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="check_circle",
    )
    def mark_as_delivered(self, request, queryset):
        self._bulk_update_status(
            request,
            queryset,
            OrderStatus.DELIVERED,
            _("Order %(order_id)s marked as delivered"),
        )

    @action(
        description=_("Mark selected orders as completed"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="task_alt",
    )
    def mark_as_completed(self, request, queryset):
        self._bulk_update_status(
            request,
            queryset,
            OrderStatus.COMPLETED,
            _("Order %(order_id)s marked as completed"),
        )

    @action(
        description=_("Mark selected orders as returned"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="assignment_return",
    )
    def mark_as_returned(self, request, queryset):
        # Stock is deliberately untouched: the goods come back days later
        # and may be damaged, so restocking is a staff decision on the
        # physical parcel (docs/order/shipping-acs.md §5.1).
        self._bulk_update_status(
            request,
            queryset,
            OrderStatus.RETURNED,
            _("Order %(order_id)s marked as returned"),
        )

    @action(
        description=_("Mark selected orders as refunded"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="currency_exchange",
    )
    def mark_as_refunded(self, request, queryset):
        # The order status only; the money moves through the "Refund"
        # action below (``RefundService.refund_order``) or the provider's
        # refund webhook, neither of which changes ``status``
        # (docs/order/payments.md §4.2).
        self._bulk_update_status(
            request,
            queryset,
            OrderStatus.REFUNDED,
            _("Order %(order_id)s marked as refunded"),
        )

    @action(
        description=_("Confirm payment received"),
        icon="payments",
        permissions=["change", "confirm_payment"],
        dialog=ActionDialog(
            title=_("Confirm the bank transfer arrived"),
            description=_(
                "Records the transfer on the order's payment ledger and "
                "marks the order paid. Who confirmed it, when and how much "
                "is kept on the order. Only for a bank-transfer order that "
                "is still waiting for its payment."
            ),
            form_class=ConfirmPaymentForm,
        ),
    )
    def confirm_offline_payment(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        order = Order.objects.get(pk=object_id)
        amount = Money(form.cleaned_data["amount"], order.amount_due.currency)
        try:
            OfflineSettlementService.confirm_offline_payment(
                order,
                amount=amount,
                reference=form.cleaned_data["reference"],
                confirmed_by=request.user.email,
                note=form.cleaned_data["note"],
            )
        except PaymentError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.log_change(
                request,
                order,
                f"Confirmed the bank transfer {form.cleaned_data['reference']}"
                f" of {amount}",
            )
            self.message_user(
                request,
                _("Order %(order_id)s is marked paid.")
                % {"order_id": order.id},
                messages.SUCCESS,
            )
        return HttpResponse(
            headers={
                "HX-Redirect": reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )

    def has_confirm_payment_permission(self, request, object_id=None):
        """Offered only where it applies: a bank-transfer order still
        waiting for its payment. Anything else is refused here too, so a
        forged request for another order does nothing."""
        return (
            object_id is not None
            and Order.objects.filter(
                pk=object_id,
                payment_status=PaymentStatus.PENDING,
                pay_way__settlement=PaySettlement.OFFLINE_TRANSFER,
            ).exists()
        )

    @action(
        description=_("Return and refund"),
        icon="currency_exchange",
        permissions=["change", "refund"],
        dialog=ActionDialog(
            title=_("Return and refund"),
            description=_(
                "Pick the lines that came back, with their units, and "
                "whether the shipping goes back too: they are refunded for "
                "what they were sold for, and their credit document carries "
                "their VAT rates. Or give a goodwill amount instead. Pays "
                "back through the payment provider, or records the cash on "
                "delivery you paid back yourself; a part refund can be "
                "followed by more. The order status is not changed."
            ),
            form_class=ReturnOrderForm,
        ),
    )
    def refund_payment(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        order = Order.objects.get(pk=object_id)
        currency = order.amount_due.currency
        by_lines = form.by_lines()
        include_shipping = form.shipping()
        reason_code = form.cleaned_data["reason"]
        note = form.cleaned_data["note"]
        retrying = form.retrying()
        free_lines = False
        try:
            # Quoted once, here: a refund that lands meanwhile changes what
            # the lines are worth, and the service says so (a PaymentError),
            # never a server error.
            value = form.requested_amount()
            # Lines worth nothing (a free gift) move no money, only the
            # shelf (the form refuses this without the restock option).
            free_lines = by_lines and value == 0
            if not free_lines:
                requested = Money(value, currency)
                result = RefundService.refund_order(
                    order,
                    amount=None if by_lines else requested,
                    reason=note,
                    reason_code=reason_code,
                    repayment_reference=form.cleaned_data.get(
                        "repayment_reference", ""
                    ),
                    lines=() if retrying else form.lines(),
                    include_shipping=False if retrying else include_shipping,
                    retry_request_id=(
                        form.pending.request_id if retrying else None
                    ),
                )
        except PaymentError as exc:
            # The service names the exact reason (nothing left to refund,
            # more than the remainder, a line refunded past what was sold,
            # not paid through a provider).
            self.message_user(request, str(exc), messages.ERROR)
        else:
            reason = RefundService.reason_text(reason_code, note)
            if free_lines:
                self._restock(request, order.pk, form.units(), reason)
                return HttpResponse(
                    headers={
                        "HX-Redirect": reverse(
                            "admin:order_order_change", args=[object_id]
                        ),
                    }
                )
            if result.paid_something:
                # Money moved, so staff are on record for it even when the
                # rest was declined.
                self.log_change(
                    request,
                    order,
                    f"Refunded {result.value_returned} of {requested}: "
                    f"{reason}",
                )
            if result.complete and result.paid_something:
                self.message_user(
                    request,
                    _("Order %(order_id)s refunded %(amount)s.")
                    % {
                        "order_id": order.id,
                        "amount": money(result.value_returned.amount),
                    },
                    messages.SUCCESS,
                )
            elif result.paid_something:
                self.message_user(
                    request,
                    _(
                        "Order %(order_id)s: %(refunded)s of %(requested)s "
                        "refunded; the rest was declined: %(reason)s"
                    )
                    % {
                        "order_id": order.id,
                        "refunded": money(result.value_returned.amount),
                        "requested": money(requested.amount),
                        "reason": (result.declined or {}).get("error", ""),
                    },
                    messages.ERROR,
                )
            else:
                self.message_user(
                    request,
                    _(
                        "Order %(order_id)s was not refunded; see the order "
                        "history."
                    )
                    % {"order_id": order.id},
                    messages.ERROR,
                )
            if form.cleaned_data.get("restock"):
                if result.complete and result.paid_something:
                    self._restock(request, order.pk, form.units(), reason)
                else:
                    self.message_user(
                        request,
                        _(
                            "The units were not put back in stock because "
                            "the refund was not made in full."
                        ),
                        messages.WARNING,
                    )
            elif result.paid_something and self.has_restock_permission(
                request, object_id
            ):
                # A refund of goods usually has the goods coming back: offer
                # the shelf next, never do it unasked (they may be damaged).
                self.message_user(
                    request,
                    _(
                        "Did the goods come back? Use "
                        '"Restock returned items" to put them back in stock.'
                    ),
                    messages.INFO,
                )
        return HttpResponse(
            headers={
                "HX-Redirect": reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )

    def _restock(
        self,
        request: HttpRequest,
        order_id: int,
        quantities: dict[int, int],
        reason: str,
    ) -> None:
        """Put returned units back in stock under the order lock, and say
        so. One path for the return dialog and the restock-only action: a
        failure (a status that takes no returns, units already put back)
        leaves nothing restocked and is shown to staff."""
        try:
            with transaction.atomic():
                # The order lock serialises this with a cancel and with a
                # second restock; ``OrderItem.refund`` judges the status
                # under it, so the API and this action share one rule.
                order = Order.objects.select_for_update().get(pk=order_id)
                for item in OrderItem.objects.filter(
                    order=order, pk__in=quantities
                ).order_by("pk"):
                    item.refund(
                        quantities[item.pk],
                        performed_by=request.user,
                        reason=reason[:RESTOCK_REASON_MAX_LENGTH],
                    )
                total = sum(quantities.values())
                self.log_change(
                    request,
                    order,
                    f"Restocked {total} returned unit(s): {reason}",
                )
        except ValidationError as exc:
            # Atomic: nothing was put back, so the dialog can be retried.
            self.message_user(request, " ".join(exc.messages), messages.ERROR)
        else:
            self.message_user(
                request,
                ngettext(
                    "Order %(order_id)s: %(count)s unit put back in stock.",
                    "Order %(order_id)s: %(count)s units put back in stock.",
                    total,
                )
                % {"order_id": order.id, "count": total},
                messages.SUCCESS,
            )

    @action(
        description=_("Restock returned items"),
        icon="inventory_2",
        permissions=["restock"],
        dialog=ActionDialog(
            title=_("Restock returned items"),
            description=_(
                "Puts the units that came back on the shelf and records "
                "them on the order's lines, each in its own product (a "
                "variant is a product). Only units not put back yet can "
                'be entered. Pays nothing back: use "Return and refund" '
                "for the money, which can restock in the same step."
            ),
            form_class=RestockReturnedForm,
        ),
    )
    def restock_returned(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        if object_id is None:
            raise Http404
        self._restock(
            request,
            object_id,
            form.quantities(),
            form.cleaned_data["reason"],
        )
        return HttpResponse(
            headers={
                "HX-Redirect": reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )

    def has_restock_permission(self, request, object_id=None):
        """Only where goods can come back: a delivered, completed or
        returned order with units not put back yet, for a user who may
        change order lines. The permission is checked here, not named in
        ``permissions=``: Unfold's system check looks a dotted permission up
        in the database, and checks must not touch it."""
        return (
            object_id is not None
            and request.user.has_perm("order.change_orderitem")
            and OrderItem.objects.filter(
                order_id=object_id,
                order__status__in=RETURN_HANDLING_STATUSES,
                refunded_quantity__lt=F("quantity"),
            ).exists()
        )

    def has_decide_chargeback_permission(self, request, object_id=None):
        """Offered where a lost dispute exists, whatever has been decided
        so far: the service refuses a change that has gone too far."""
        return (
            object_id is not None
            and PaymentTransaction.objects.filter(
                order_id=object_id, kind=PaymentTransactionKind.CHARGEBACK
            ).exists()
        )

    def has_refund_permission(self, request, object_id=None):
        """Money moves from here, so only where money can still be refunded
        (``PaymentLedger.refund_open``), whatever the order's status: a return, a
        goodwill refund, or a canceled order whose automatic refund was
        declined (the "Canceled orders to refund" worklist)."""
        order = (
            Order.objects.filter(pk=object_id).first()
            if object_id is not None
            else None
        )
        return order is not None and PaymentLedger.refund_open(order)

    @action(
        description=_("Record refund outcome"),
        icon="fact_check",
        permissions=["change", "record_refund_outcome"],
        dialog=ActionDialog(
            title=_("Record refund outcome"),
            description=_(
                "A refund was sent to the payment provider and its result "
                "is still not known after the automatic lookup. Check the "
                "provider's dashboard and record whether it was made. It "
                "holds its money until you do."
            ),
            form_class=RecordRefundOutcomeForm,
        ),
    )
    def record_refund_outcome(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        attempt = form.cleaned_data["attempt"]
        settled = (
            form.cleaned_data["outcome"]
            == RecordRefundOutcomeForm.OUTCOME_SETTLED
        )
        try:
            refund_reconciliation.record_outcome(
                attempt,
                user=request.user,
                settled=settled,
                reference=form.cleaned_data["reference"],
            )
        except PaymentError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.log_change(
                request,
                attempt.order,
                f"Recorded the refund of {attempt.amount} as "
                f"{'made' if settled else 'not made'}",
            )
            self.message_user(
                request,
                _("The refund outcome is recorded."),
                messages.SUCCESS,
            )
        return HttpResponse(
            headers={
                "HX-Redirect": reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )

    def has_record_refund_outcome_permission(self, request, object_id=None):
        """Offered where the automatic lookup asked the provider about an
        overdue refund and could not decide it."""
        return (
            object_id is not None
            and RefundAttempt.objects.awaiting_staff()
            .filter(order_id=object_id)
            .exists()
        )

    @action(
        description=_("Acknowledge receipt differences"),
        icon="task_alt",
        permissions=["change", "acknowledge_uncovered"],
        dialog=ActionDialog(
            title=_("Acknowledge receipt differences"),
            description=_(
                "Clears the dashboard alerts for money refunded past the receipt "
                "and for goods the customer kept that the receipt lacks. It is "
                "recorded in the order's history with your name. Use it once you "
                "have settled the difference with your accountant."
            ),
        ),
    )
    def acknowledge_uncovered(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Clear the dashboard alerts for money refunded past the receipt
        and for a receipt short of goods the customer kept: staff looked at
        the order's history and settled it with the accountant. Recorded in
        the order's history with who did it."""
        order = Order.objects.get(pk=object_id)
        with transaction.atomic():
            Order.objects.select_for_update().get(pk=order.pk)
            credit_allocation.acknowledge_uncovered(order, user=request.user)
        self.log_change(
            request,
            order,
            "Acknowledged the money beyond, or goods short of, the receipt",
        )
        messages.success(
            request,
            _(
                "The money beyond the receipt and the goods short of it "
                "are acknowledged."
            ),
        )
        return hx_redirect(self._order_change_url(object_id))

    def has_acknowledge_uncovered_permission(self, request, object_id=None):
        """Offered while the order has refunded money past its receipt,
        or a receipt short of goods, that nobody acknowledged."""
        return (
            object_id is not None
            and credit_allocation.uncovered_orders()
            .filter(order_id=object_id)
            .exists()
        )

    @action(
        description=_("Settle chargeback (goods)"),
        icon="gavel",
        permissions=["change", "decide_chargeback"],
        dialog=ActionDialog(
            title=_("Settle chargeback"),
            description=_(
                "A lost dispute took money back; say whether the goods "
                "came back. Returned or not delivered credits the receipt "
                "(retail credit document), as a refund does. The customer "
                "keeping the goods leaves the sale as it is."
            ),
            form_class=ChargebackDecisionForm,
        ),
    )
    def decide_chargeback(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        order = Order.objects.get(pk=object_id)
        try:
            changed = decide_chargebacks(
                order.pk, goods_returned=form.goods_returned, user=request.user
            )
        except ChargebackDecisionError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            if changed:
                self.log_change(
                    request,
                    order,
                    "Chargeback goods returned"
                    if form.goods_returned
                    else "Chargeback goods kept by the customer",
                )
            self.message_user(
                request,
                _("Order %(order_id)s: the chargeback is settled.")
                % {"order_id": order.id}
                if changed
                else _("Order %(order_id)s: nothing to change.")
                % {"order_id": order.id},
                messages.SUCCESS,
            )
        return HttpResponse(
            headers={
                "HX-Redirect": reverse(
                    "admin:order_order_change", args=[object_id]
                ),
            }
        )

    def has_issuing_permission(self, request, object_id=None):
        """The "Invoicing & myDATA" actions exist only for a store whose
        retail receipts the platform can ISSUE (``MyDataConfig.is_ready``:
        enabled, environment, FHM ground, credentials). Any other store
        issues them outside the platform, so the actions are hidden and
        refused. Whether the receipt pages are SHOWN is the weaker
        ``retail_documents`` feature (``MYDATA_ENABLED``,
        ``admin.features``): a store that switched myDATA on but is not
        ready still sees where its receipts will appear."""
        return self._issues_receipts(request)

    @staticmethod
    def _issues_receipts(request) -> bool:
        """Whether the platform issues this store's retail receipts
        (``MyDataConfig.is_ready``), read once per request: Unfold asks the
        permission once per action, and the order page also needs it for
        its Receipt card."""
        from order.accounting.mydata.config import load_config

        issues = getattr(request, "_platform_issues_receipts", None)
        if issues is None:
            issues = load_config().is_ready()
            request._platform_issues_receipts = issues
        return issues

    def _bulk_update_status(
        self, request, queryset, target_status, success_message
    ):
        # No outer ``transaction.atomic``: ``update_order_status`` is atomic
        # per row, so a batch-wide rollback would undo successful updates
        # just because one selected row is in a terminal/invalid state.
        # ``update_order_status`` raises ``InvalidStatusTransitionError`` (an
        # ``OrderServiceError``, NOT a ``ValueError``) for an illegal
        # transition — catching only ``ValueError`` let that bubble to a 500
        # and roll back the whole batch (G0245). Mirrors ``mark_as_canceled``.
        from order.exceptions import OrderServiceError

        for order in queryset:
            try:
                OrderLifecycleService.update_order_status(order, target_status)
                self.message_user(
                    request,
                    success_message % {"order_id": order.id},
                )
            except RefundOutstandingError as e:
                self.message_user(
                    request,
                    _(
                        "Order %(order_id)s skipped: refund its payment "
                        "first. %(amount)s paid for it has not gone back "
                        "yet, counting refunds still waiting for an answer."
                    )
                    % {"order_id": order.id, "amount": money(e.refundable)}
                    if e.refundable > 0
                    else _(
                        "Order %(order_id)s skipped: refund its payment first."
                    )
                    % {"order_id": order.id},
                    level="warning",
                )
            except (ValueError, OrderServiceError) as e:
                self.message_user(
                    request,
                    _("Order %(order_id)s skipped: %(reason)s")
                    % {"order_id": order.id, "reason": str(e)},
                    level="warning",
                )

    @action(
        description=_("Cancel selected orders and restore stock"),
        permissions=["change"],
        variant=ActionVariant.DANGER,
        icon="cancel",
    )
    def mark_as_canceled(self, request, queryset):
        # No outer ``transaction.atomic`` here: ``OrderLifecycleService.cancel_order``
        # is already wrapped in its own atomic, and a batch-wide
        # rollback would undo successful cancels just because one
        # selected row is in a terminal state. Verified by prod admin
        # action on 2026-05-16 — selecting a mix of cancellable and
        # COMPLETED orders raised ``OrderCancellationError`` for the
        # COMPLETED row, bubbled up to a 500, and rolled back the
        # earlier successful cancel.
        from order.exceptions import OrderCancellationError

        for order in queryset:
            try:
                canceled, refund_info = OrderLifecycleService.cancel_order(
                    order, customer_initiated=False
                )
                self.message_user(
                    request,
                    _("Order %(order_id)s marked as canceled")
                    % {"order_id": order.id},
                )
                courier_error = (
                    (canceled.metadata or {})
                    .get("cancellation", {})
                    .get("shipment_cancel", {})
                    .get("error")
                )
                if courier_error:
                    # Staff cancels go through whatever the courier says,
                    # so the parcel may still be delivered: say so here,
                    # not only in the order's metadata and history.
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled but the courier "
                            "did not cancel its parcel (%(error)s); arrange "
                            "its return with the courier."
                        )
                        % {"order_id": order.id, "error": courier_error},
                        level="error",
                    )
                elif unanswered := (canceled.metadata or {}).get(
                    SHIPMENT_CANCEL_UNANSWERED_KEY
                ):
                    # The courier gave no answer: the sweep asks again
                    # by itself, but the parcel is live meanwhile and may
                    # be collected, so staff are told so now.
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled, but the "
                            "courier gave no answer to the parcel cancel "
                            "(%(error)s). The parcel is still live and can "
                            "be picked up meanwhile: call the courier if it "
                            "must not ship. The cancel is also asked again "
                            "automatically every %(every)s minutes for up "
                            "to %(hours)s hours, and the order's history "
                            "says if it never answers."
                        )
                        % {
                            "order_id": order.id,
                            "error": unanswered.get("last_error", ""),
                            "every": (
                                settings.ORDER_SHIPMENT_CANCEL_SWEEP_EVERY_MINUTES
                            ),
                            "hours": settings.ORDER_SHIPMENT_CANCEL_RETRY_HOURS,
                        },
                        level="warning",
                    )
                elif SHIPMENT_CANCEL_PENDING_FLAG in (canceled.metadata or {}):
                    # The shipment is being worked on elsewhere (another
                    # cancel, a creation in flight), so the courier has
                    # not answered and nothing is recorded yet. Not an
                    # error: the sweep asks again by itself.
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled. Its parcel "
                            "is already being worked on at the courier, "
                            "so the courier's answer to the cancel is not "
                            "recorded yet. The courier is asked again "
                            "automatically within %(minutes)s minutes, "
                            "and a refusal is noted in the order's "
                            "history."
                        )
                        % {
                            "order_id": order.id,
                            "minutes": shipment_cancel_wait_minutes(),
                        },
                    )
                if refund_info and refund_info.get("dispute_open"):
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled, but a dispute "
                            "is open on its payment, so the refund waits "
                            "until the dispute closes. Refund it then."
                        )
                        % {"order_id": order.id},
                        level="error",
                    )
                elif refund_info and not refund_info["refunded"]:
                    # The order is canceled and the money is still with
                    # the shop: say so, or "marked as canceled" reads as
                    # a finished job. The cause is in the order history.
                    self.message_user(
                        request,
                        _(
                            "Order %(order_id)s was canceled but its "
                            "payment was not refunded; see the order "
                            "history."
                        )
                        % {"order_id": order.id},
                        level="error",
                    )
            except OrderCancellationError as e:
                # Order not eligible (already shipped, delivered,
                # cancelled, etc.). Skip and report — not a server
                # error.
                self.message_user(
                    request,
                    _("Order %(order_id)s skipped: %(reason)s")
                    % {"order_id": order.id, "reason": e.reason},
                    level="warning",
                )
            except Exception as e:  # pragma: no cover — defensive
                logger.exception(
                    "Bulk cancel failed for order %s",
                    order.id,
                )
                self.message_user(
                    request,
                    _(
                        "Order %(order_id)s: unexpected error "
                        "(%(error)s) — check logs"
                    )
                    % {"order_id": order.id, "error": e.__class__.__name__},
                    level="error",
                )

    # --- Invoice detail actions ---------------------------------------
    # Unfold detail-action signature is ``(self, request, object_id)`` —
    # the URL pattern is ``<path:object_id>/<url_path>/``.

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "invoice/<int:invoice_id>/download/",
                self.admin_site.admin_view(self.invoice_download_view),
                name="order_invoice_download",
            ),
            path(
                "credit/<int:credit_id>/download/",
                self.admin_site.admin_view(self.credit_download_view),
                name="order_credit_download",
            ),
        ]
        return custom + urls

    def invoice_download_view(self, request, invoice_id: int):
        """Stream the invoice PDF back through admin auth.

        Works for any storage backend (S3 / FileSystem) because we
        open the file via the storage API rather than redirecting to
        ``document_file.url``. Keeps the download gated by the admin
        login (not a one-shot signed URL).
        """
        try:
            invoice = Invoice.objects.select_related("order").get(pk=invoice_id)
        except Invoice.DoesNotExist as exc:
            raise Http404(_("Receipt not found.")) from exc
        if not invoice.has_document():
            raise Http404(_("Receipt PDF has not been generated yet."))
        return FileResponse(
            invoice.document_file.open("rb"),
            content_type="application/pdf",
            as_attachment=True,
            filename=f"{invoice.invoice_number}.pdf",
        )

    def credit_download_view(self, request, credit_id: int):
        """Stream a credit document's PDF back through admin auth."""
        try:
            credit = RetailCredit.objects.get(pk=credit_id)
        except RetailCredit.DoesNotExist as exc:
            raise Http404(_("Credit document not found.")) from exc
        if not credit.has_document():
            raise Http404(_("Credit document PDF has not been rendered yet."))
        return FileResponse(
            credit.document_file.open("rb"),
            content_type="application/pdf",
            as_attachment=True,
            filename=f"{credit.credit_number}.pdf",
        )

    @staticmethod
    def _order_change_url(object_id) -> str:
        return reverse("admin:order_order_change", args=[object_id])

    def _redirect_to_order_change(self, object_id):
        return redirect(self._order_change_url(object_id))

    @action(
        description=_("Issue receipt (myDATA)"),
        variant=ActionVariant.PRIMARY,
        icon="receipt_long",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Issue the receipt"),
            description=_(
                "Generates the order's retail receipt, registers it with AADE and "
                "emails it to the customer. Only for an order that has shipped and "
                "has no receipt yet."
            ),
        ),
    )
    def issue_receipt_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Issue the order's retail receipt now (generate, register with
        AADE, email).

        The platform issues it by itself when the order ships while
        ``MYDATA_AUTO_SUBMIT`` is on; this is for a store that issues by
        hand, and for an order whose receipt never got a row (a failure
        before it was created). Exactly once per order: an order that
        already has its receipt is not issued a second one.
        """
        from order.tasks.fiscal import generate_order_invoice

        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        if not receipt_issuable(order):
            messages.warning(
                request,
                _(
                    "A retail receipt is issued for a receipt order once it "
                    "has shipped. Order #%(order_id)s is %(doc)s, status "
                    "%(status)s."
                )
                % {
                    "order_id": order.id,
                    "doc": order.get_document_type_display(),
                    "status": order.get_status_display(),
                },
            )
            return hx_redirect(self._order_change_url(object_id))

        if not Invoice.objects.filter(order=order).exists():
            # The receipt would wait for a refund claim still PENDING
            # (``ReceiptDeferred``): say so now, and leave it to the
            # periodic task, rather than "Scheduled" for nothing.
            with transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=order.pk)
                credit_allocation.allocate_order(locked)
                waiting = credit_allocation.undecided(locked)
            if waiting:
                from order.tasks.fiscal import set_receipt_deferred

                set_receipt_deferred(order.id, True)
                messages.warning(
                    request,
                    _(
                        "The receipt of order #%(order_id)s is deferred: it "
                        "waits for %(blockers)s to be settled, and is "
                        "issued by itself once it is."
                    )
                    % {
                        "order_id": order.id,
                        "blockers": credit_allocation.describe_blockers(order),
                    },
                )
                return hx_redirect(self._order_change_url(object_id))

        generate_order_invoice.delay(order.id)
        messages.success(
            request,
            _("Scheduled the receipt for order #%(order_id)s.")
            % {"order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Issue credit documents (myDATA)"),
        variant=ActionVariant.PRIMARY,
        icon="receipt",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Issue the credit documents"),
            description=_(
                "Issues the retail credit documents this order owes and sends to "
                "AADE any that it has not registered. Nothing is issued before the "
                "receipt is registered."
            ),
        ),
    )
    def issue_credit_documents_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Issue the retail credit documents the order owes, and resubmit
        any that AADE has not registered.

        Automatic while ``MYDATA_AUTO_SUBMIT`` is on (one per refund, once
        the receipt is registered); this is for a store that issues by
        hand and for a credit that was refused or never answered, and it
        releases a canceled order's receipt myDATA could not see, held for
        staff (``order.tasks.fiscal.credit_receipt_held_for_staff``), to the
        credit path.
        """
        from order.tasks.fiscal import (
            credit_receipt_held_for_staff,
            issue_pending_credits,
        )

        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        # A receipt myDATA could not see, held for staff, is released to
        # the credit path, which issues them itself.
        if not credit_receipt_held_for_staff(order):
            issue_pending_credits.delay(order.id)
        messages.success(
            request,
            _(
                "Scheduled the credit documents for order #%(order_id)s. "
                "Nothing is issued before the receipt is registered with "
                "AADE."
            )
            % {"order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Regenerate receipt (same number)"),
        variant=ActionVariant.WARNING,
        icon="refresh",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Regenerate the receipt"),
            description=_(
                "Renders the receipt PDF again under the same number and date. Use "
                "it to fix a damaged PDF or to apply an updated seller address or "
                "VAT number."
            ),
        ),
    )
    def regenerate_invoice(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Re-render the receipt PDF + snapshots in place.

        Preserves the original ``invoice_number`` and ``issue_date`` so
        the sequential register stays gap-free (Greek tax law). Only
        the PDF, seller / buyer snapshots, and derived totals are
        refreshed — use this to fix a corrupted PDF or to apply an
        updated seller address/VAT ID without breaking audit traceability.
        An order with no receipt has nothing to regenerate: issuing one is
        "Issue receipt".
        """
        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        try:
            invoice = generate_invoice(order, force=True)
        except ReceiptNotIssuable as refusal:
            messages.warning(request, str(refusal))
            return hx_redirect(self._order_change_url(object_id))
        except Exception as exc:
            logger.exception(
                "Admin invoice regeneration failed for order %s", order.id
            )
            messages.error(
                request,
                _("Invoice regeneration failed: %(err)s") % {"err": str(exc)},
            )
            return hx_redirect(self._order_change_url(object_id))

        messages.success(
            request,
            _(
                "Invoice %(num)s refreshed for order #%(order_id)s "
                "(number preserved; PDF + snapshots regenerated)."
            )
            % {"num": invoice.invoice_number, "order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Send receipt to myDATA"),
        variant=ActionVariant.PRIMARY,
        icon="cloud_upload",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Send the receipt to myDATA"),
            description=_(
                "Submits this order's receipt to AADE now. Its status and MARK "
                "appear on the receipt once AADE answers."
            ),
        ),
    )
    def send_invoice_to_mydata_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Dispatch a manual myDATA submission for this order.

        Fire-and-forget via the Celery task so the admin response
        returns instantly. Status becomes visible on the Invoice
        admin's ``myDATA`` column within seconds.
        """
        try:
            order = Order.objects.select_related("invoice").get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        invoice = getattr(order, "invoice", None)
        if invoice is None or not invoice.has_document():
            messages.warning(
                request,
                _(
                    "Order #%(order_id)s has no rendered invoice yet — "
                    "generate the invoice first, then submit to myDATA."
                )
                % {"order_id": order.id},
            )
            return hx_redirect(self._order_change_url(object_id))

        from order.tasks.fiscal import send_invoice_to_mydata

        send_invoice_to_mydata.delay(order.id)
        messages.success(
            request,
            _(
                "Scheduled myDATA submission for invoice %(num)s "
                "(order #%(order_id)s). Refresh the Invoice admin to "
                "see the MARK once AADE responds."
            )
            % {"num": invoice.invoice_number, "order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Cancel receipt in myDATA (issued in error)"),
        variant=ActionVariant.DANGER,
        icon="cancel",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Cancel the receipt in myDATA"),
            description=_(
                "Cancels this receipt at AADE. It cannot be undone. Only "
                "for a receipt issued in error and never used: a sale that "
                "did not happen is undone by a credit document instead."
            ),
        ),
    )
    def cancel_mydata_invoice_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Schedule a ``CancelInvoice`` call for this order's MARK.

        Only for a receipt issued in error, and only once it has been
        registered. A sale that did not happen is undone by a credit
        document, never by cancelling the receipt.
        """
        try:
            order = Order.objects.select_related("invoice").get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        invoice = getattr(order, "invoice", None)
        if invoice is None or not invoice.mydata_mark:
            messages.warning(
                request,
                _(
                    "No myDATA MARK on file for order #%(order_id)s — "
                    "nothing to cancel."
                )
                % {"order_id": order.id},
            )
            return hx_redirect(self._order_change_url(object_id))

        from order.tasks.fiscal import cancel_mydata_invoice

        cancel_mydata_invoice.delay(order.id)
        messages.success(
            request,
            _(
                "Scheduled myDATA cancellation for MARK %(mark)s "
                "(order #%(order_id)s)."
            )
            % {"mark": invoice.mydata_mark, "order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Download shipping voucher (PDF)"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="download",
    )
    def download_shipping_voucher(self, request, object_id):
        """Stream the carrier voucher PDF for the order's shipment.

        Provider-agnostic: routes through ``ShippingService`` so it
        works for BoxNow, ACS, and any future carrier that registers
        an adapter. Mirrors the same action on each carrier-specific
        ShipmentAdmin — admins triaging orders rarely click through
        to the shipment detail page, so duplicating the button here
        saves a hop. Falls back to a flash message + redirect when
        the order has no carrier attached or the carrier hasn't yet
        minted a voucher.
        """
        from django.http import HttpResponse

        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return self._redirect_to_order_change(object_id)

        adapter = ShippingService.adapter_for_order(order)
        if adapter is None:
            messages.warning(
                request,
                _(
                    "Order #%(order_id)s has no shipping carrier "
                    "attached — nothing to download."
                )
                % {"order_id": order.id},
            )
            return self._redirect_to_order_change(object_id)

        shipment = adapter.shipment_for_order(order)
        if shipment is None:
            messages.warning(
                request,
                _(
                    "No shipment row for order #%(order_id)s — the "
                    "create-shipment task has not run yet."
                )
                % {"order_id": order.id},
            )
            return self._redirect_to_order_change(object_id)

        # The carrier says whether it has booked the shipment
        # (``has_label``). Until it has, the shipment is still in a
        # pre-creation state (``pending_creation``, ``failed_creation``,
        # etc.) and there is no label to fetch: say so instead of
        # showing the carrier's raw API error in the flash bar.
        if not adapter.has_label(shipment):
            labelled = adapter.shipment_state(shipment)
            state = labelled[1] if labelled else "pending"
            messages.warning(
                request,
                _(
                    "No voucher available for order #%(order_id)s — "
                    "the %(carrier)s shipment is in state "
                    "'%(state)s'. The carrier has not yet assigned a "
                    "voucher number."
                )
                % {
                    "order_id": order.id,
                    "carrier": adapter.code,
                    "state": state,
                },
            )
            return self._redirect_to_order_change(object_id)

        try:
            pdf_bytes = adapter.fetch_label_bytes(shipment)
        except Exception:
            logger.exception(
                "Admin download_shipping_voucher failed for order %s",
                order.id,
            )
            messages.error(
                request,
                _(
                    "Failed to fetch %(carrier)s voucher for order"
                    " #%(order_id)s. The carrier API responded with"
                    " an error — see backend logs for the full"
                    " traceback."
                )
                % {"carrier": adapter.code, "order_id": order.id},
            )
            return self._redirect_to_order_change(object_id)

        identifier = getattr(shipment, "voucher_no", None) or getattr(
            shipment, "parcel_id", None
        )
        filename = f"{adapter.code}-voucher-{identifier}.pdf"
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Content-Length"] = str(len(pdf_bytes))
        return response

    @action(
        description=_("Customer's orders"),
        permissions=["view"],
        icon="person_search",
        variant=ActionVariant.INFO,
    )
    def view_customer_orders_row(self, request, object_id):
        """Jump from a row to the changelist filtered by the same customer.

        Saves a click for support tickets where the agent is on order N
        and needs to see the customer's other orders. We use email as
        the join key because guest orders share email but not user_id.
        """
        try:
            order = Order.objects.only("id", "user_id", "email").get(
                pk=object_id
            )
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return redirect("admin:order_order_changelist")

        url = reverse("admin:order_order_changelist")
        # Prefer linking by user FK when authenticated; fall back to
        # email for guest checkouts. `q=<email>` hits search_fields.
        if order.user_id:
            return redirect(f"{url}?user__id__exact={order.user_id}")
        return redirect(f"{url}?q={order.email}")
