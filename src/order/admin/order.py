"""The order admin: its fieldsets, querysets, URLs and downloads, over the
mixins that hold its displays and actions (``order_displays``,
``order_status_actions``, ``order_payment_actions``, ``order_fiscal_actions``,
all on ``order_helpers``)."""

from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import FileResponse, Http404
from django.urls import path
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    ChoicesDropdownFilter,
    MultipleChoicesDropdownFilter,
    RangeDateTimeFilter,
)

from admin.base import BaseModelAdmin
from admin.features import Gate
from admin.filters import RelatedDropdownFilter
from order.admin.forms import OrderChangeForm
from order.admin.order_displays import OrderDisplaysMixin
from order.admin.order_filters import (
    BooksFilter,
    ChargebackDecisionFilter,
    FollowUpFilter,
    OrderCartSourceFilter,
    OrderSourceFilter,
    OverchargedFilter,
    PaymentReviewFilter,
    RecentOrdersFilter,
    RefundOwedFilter,
    WholesaleOrderFilter,
)
from order.admin.order_fiscal_actions import OrderFiscalActionsMixin
from order.admin.order_inlines import (
    InvoiceInline,
    OrderHistoryInline,
    OrderItemInline,
    OrderLegalAcceptanceInline,
    OrderWithdrawalInline,
    PaymentTransactionInline,
    RetailCreditInline,
)
from order.admin.order_payment_actions import OrderPaymentActionsMixin
from order.admin.order_status_actions import OrderStatusActionsMixin
from order.enum.document_type import OrderDocumentTypeEnum
from order.models.invoice import Invoice
from order.models.order import Order
from order.models.retail_credit import RetailCredit
from shipping.interfaces import registered_providers, shipment_relations
from shipping.services import ShippingService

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
class OrderAdmin(
    OrderDisplaysMixin,
    OrderStatusActionsMixin,
    OrderPaymentActionsMixin,
    OrderFiscalActionsMixin,
    BaseModelAdmin,
):
    form = OrderChangeForm

    # Actions a GET may run: downloads and a redirect. The voucher
    # download is not a pure read for ACS: on a cache miss
    # ``AcsDocuments.fetch_label_bytes`` asks ACS to print the voucher and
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
        # Kept by the payment ledger (``Overcharge.sync_overcharge``).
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
        OrderWithdrawalInline,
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

    def changeform_view(
        self, request, object_id=None, form_url="", extra_context=None
    ):
        """A save holds the order's row lock from before the order is read
        until the commit, as the API's ``PUT``/``PATCH`` does
        (``LockObjectForUpdateMixin``). The edit rules (``Order.clean()``,
        ``order.edit_rules``) read the courier's voucher, which the carrier
        paths write under the same lock (``shipping.locks``): without it a
        voucher saved after the form was judged and before it was written
        would carry the old address."""
        if request.method != "POST" or object_id is None:
            return super().changeform_view(
                request, object_id, form_url, extra_context
            )
        with transaction.atomic():
            try:
                list(
                    Order._base_manager.select_for_update(no_key=True)
                    .filter(pk=unquote(object_id))
                    .values_list("pk", flat=True)
                )
            except ValueError, TypeError, ValidationError:
                pass  # a malformed key: ``get_object`` answers "not found"
            return super().changeform_view(
                request, object_id, form_url, extra_context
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
