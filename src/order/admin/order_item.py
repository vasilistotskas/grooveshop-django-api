from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    RangeDateTimeFilter,
)
from unfold.decorators import display

from admin.base import BaseModelAdmin
from admin.displays import (
    ORDER_STATUS_VARIANT,
    change_link,
    money,
)
from admin.filters import NumberRangeFilter
from order.models.invoice import Invoice
from order.models.item import OrderItem
from order.models.order import Order
from order.vat_snapshot import write_vat_lines


@admin.register(OrderItem)
class OrderItemAdmin(BaseModelAdmin):
    list_display = [
        "order_link",
        "order_status",
        "product_display",
        "quantity_display",
        "pricing_info",
        "refund_status_display",
        "created_at",
    ]
    # The first column is a link to another record, and a link inside a link
    # is two links to a browser, one of them empty.
    list_display_links = ["product_display"]
    card_columns = (
        "product_display",
        "order_link",
        "quantity_display",
        "pricing_info",
    )
    list_filter = [
        "order__status",
        "order__payment_status",
        ("product", AutocompleteSelectFilter),
        ("quantity", NumberRangeFilter),
        "is_refunded",
        ("created_at", RangeDateTimeFilter),
        "order__document_type",
    ]
    search_fields = [
        "id",
        "order__id",
        "order__email",
        "product_name",
        "sku",
        "product__id",
        "notes",
    ]
    # A line is the record of a sale: checkout creates it and a restock is
    # the only change made to its quantities, so everything that decides
    # what was owed, billed and taken from stock is read-only. What staff
    # can still do here is annotate it and, until the invoice is registered
    # with AADE, correct its VAT rate.
    readonly_fields = [
        "id",
        "order",
        "product",
        "product_name",
        "sku",
        "quantity",
        "price",
        "is_refunded",
        "refunded_quantity",
        "original_quantity",
        "created_at",
        "updated_at",
        "total_price",
        # Stamped at checkout, like the order's own discounts: the tax
        # documents read it (order.checkout.discounts).
        "discount_allocation",
        "refunded_amount",
        "net_price",
    ]
    list_select_related = ["order", "order__user"]

    fieldsets = (
        (
            _("Order Item Information"),
            {
                "fields": (
                    "order",
                    "product",
                    "product_name",
                    "sku",
                    "quantity",
                    "price",
                    "vat_rate",
                ),
            },
        ),
        (
            _("Returned units"),
            {
                "fields": (
                    "is_refunded",
                    "refunded_quantity",
                    "original_quantity",
                ),
            },
        ),
        (
            _("Calculations"),
            {
                "fields": (
                    "total_price",
                    "discount_allocation",
                    "refunded_amount",
                    "net_price",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            _("Additional Information"),
            {
                "fields": ("notes",),
                "classes": ("collapse",),
            },
        ),
        (
            _("System Information"),
            {
                "fields": ("id", "created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if "vat_rate" in form.changed_data:
            # The turnover report reads the VAT lines written at checkout,
            # not the line's rate: bring them in line with the receipt.
            write_vat_lines(obj.order)

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = super().get_readonly_fields(request, obj)
        # An existing line shows the rate it was sold at, which staff may
        # correct until the order's invoice is registered with AADE: from
        # then on its figures are frozen (see
        # ``invoicing._persist_invoice_row``), and an edited rate would
        # print on a regenerated PDF beside totals that no longer match.
        if (
            obj is not None
            and Invoice.objects.in_force()
            .filter(order_id=obj.order_id, mydata_mark__isnull=False)
            .exists()
        ):
            return (*readonly_fields, "vat_rate")
        return readonly_fields

    @admin.display(description=_("Order"))
    def order_link(self, obj):
        return change_link(
            self.admin_site,
            Order,
            obj.order_id,
            _("Order #%(id)s") % {"id": obj.order_id},
        )

    @display(
        description=_("Order Status"),
        label=ORDER_STATUS_VARIANT,
        ordering="order__status",
    )
    def order_status(self, obj):
        return obj.order.status, obj.order.get_status_display()

    @admin.display(description=_("Product"))
    def product_display(self, obj):
        name = obj.product_name or _("Unnamed Product")
        return f"{name} (ID: {obj.product_id})"

    @admin.display(description=_("Quantity"))
    def quantity_display(self, obj):
        if obj.refunded_quantity > 0:
            return _("total %(qty)s, refunded %(refunded)s, net %(net)s") % {
                "qty": obj.quantity,
                "refunded": obj.refunded_quantity,
                "net": obj.net_quantity,
            }
        return f"x{obj.quantity}"

    @admin.display(description=_("Pricing"))
    def pricing_info(self, obj):
        return _("%(price)s each — total %(total)s (net %(net)s)") % {
            "price": money(obj.price.amount),
            "total": money(obj.total_price.amount),
            "net": money(obj.net_price.amount),
        }

    @admin.display(description=_("Refund Status"))
    def refund_status_display(self, obj):
        # Restocked units, not money: the customer is paid back by the
        # order's refund, which this does not record.
        if obj.is_refunded:
            return _("All units back in stock")
        if obj.refunded_quantity > 0:
            return _("Back in stock (%(refunded)s/%(qty)s)") % {
                "refunded": obj.refunded_quantity,
                "qty": obj.quantity,
            }
        return _("Active")
