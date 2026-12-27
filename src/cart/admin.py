from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import (
    BooleanField,
    CharField,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    Subquery,
    Sum,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from unfold.admin import TabularInline
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    ChoicesDropdownFilter,
    DropdownFilter,
    RangeDateTimeFilter,
)
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import AlreadyGone, BaseModelAdmin
from admin.displays import (
    ORDER_SOURCE_TYPE_VARIANT,
    format_dt,
    header_two_line,
    money,
    source_badge,
)
from admin.filters import (
    AcquisitionSourceFilter,
    AnnotatedRangeFilter,
    NumberRangeFilter,
)
from cart.limits import CartLineLimit, has_room
from cart.lines import CartLines
from cart.managers.cart import abandoned_cutoff, abandoned_hours
from cart.models import Cart, CartAttribution, CartItem
from order.managers.order import awaiting_online_payment_q
from order.models.order import Order

CART_TYPE_VARIANT: dict[str, str] = {
    "user": "success",
    "guest": "default",
}

ACTIVITY_STATE_VARIANT: dict[str, str] = {
    "active": "success",
    "abandoned": "danger",
}


class CartTypeFilter(DropdownFilter):
    title = _("Cart Type")
    parameter_name = "cart_type"

    def lookups(self, request, model_admin):
        return [
            ("authenticated", _("Authenticated Users")),
            ("guest", _("Guest Users")),
            ("abandoned", _("Abandoned Carts")),
        ]

    def queryset(self, request, queryset):
        if self.value() == "authenticated":
            return queryset.filter(user__isnull=False)
        elif self.value() == "guest":
            return queryset.filter(user__isnull=True)
        elif self.value() == "abandoned":
            return queryset.filter(last_activity__lt=abandoned_cutoff())
        return queryset


class CartSourceFilter(AcquisitionSourceFilter):
    """The sources carts were started from, by name."""

    title = _("Cart source")
    model = CartAttribution


def awaiting_payment_order_id() -> Subquery:
    """The id of the order this cart's checkout already created and the
    shopper has not paid online yet, if any.

    The cart is left standing while a hosted payment is open
    (``order.payments.cart_clear``), and the order names it in
    ``metadata["cart_snapshot"]`` — order creation writes that. One
    correlated subquery in the changelist query, so neither the column
    nor the filter costs a query per row.
    """
    return Subquery(
        Order.objects.filter(awaiting_online_payment_q())
        .annotate(snapshot_cart_uuid=KT("metadata__cart_snapshot__cart_uuid"))
        .filter(snapshot_cart_uuid=Cast(OuterRef("uuid"), CharField()))
        .order_by("-id")
        .values("id")[:1]
    )


class CheckoutStateFilter(DropdownFilter):
    """Named apart from "Abandoned" (``CartTypeFilter``): that one is a
    cart idle for a day, this one a cart whose checkout is already an
    order waiting for its online payment."""

    title = _("Checkout")
    parameter_name = "checkout"

    def lookups(self, request, model_admin):
        return [("awaiting_payment", _("Checkout started, awaiting payment"))]

    def queryset(self, request, queryset):
        if self.value() == "awaiting_payment":
            return queryset.filter(awaiting_order_id__isnull=False)
        return queryset


class TotalItemsFilter(AnnotatedRangeFilter):
    title = _("Total Items")
    parameter_name = "items_quantity_total"
    whole_numbers = True

    def annotate(self, queryset):
        return queryset.annotate(
            items_quantity_total=Coalesce(Sum("items__quantity"), 0)
        )


class ActivityStatusFilter(DropdownFilter):
    """A cart's idle time against the one line the Activity column, the
    "Abandoned" filter and the cleanup task share
    (``CART_ABANDONED_HOURS``): active inside it, and the carts past it
    split by how long they have been idle."""

    title = _("Activity Status")
    parameter_name = "activity_status"

    def lookups(self, request, model_admin):
        return [
            (
                "active",
                _("Active (last %(hours)s h)") % {"hours": abandoned_hours()},
            ),
            ("recent", _("Idle for up to 7 days")),
            ("old", _("Idle for 7+ days")),
        ]

    def queryset(self, request, queryset):
        cutoff = abandoned_cutoff()
        week_ago = timezone.now() - timedelta(days=7)
        if self.value() == "active":
            return queryset.filter(last_activity__gte=cutoff)
        elif self.value() == "recent":
            return queryset.filter(
                last_activity__lt=cutoff, last_activity__gte=week_ago
            )
        elif self.value() == "old":
            return queryset.filter(last_activity__lt=min(cutoff, week_ago))
        return queryset


class CartItemInline(TabularInline):
    model = CartItem
    extra = 0
    per_page = 15
    fields = (
        "product_display",
        "quantity",
        "unit_price_display",
        "total_price_display",
        "discount_info",
    )
    readonly_fields = (
        "product_display",
        "unit_price_display",
        "total_price_display",
        "discount_info",
    )
    tab = True
    show_change_link = True

    @admin.display(description=_("Product"))
    def product_display(self, obj):
        if not obj.product:
            return "-"
        name = obj.product.safe_translation_getter(
            "name", any_language=True
        ) or _("Unnamed Product")
        return f"{name} (ID: {obj.product.id})"

    @admin.display(description=_("Unit Price"))
    def unit_price_display(self, obj):
        if not (hasattr(obj, "price") and hasattr(obj, "final_price")):
            return "-"
        if obj.price != obj.final_price:
            return _("%(price)s → %(final)s") % {
                "price": money(obj.price.amount),
                "final": money(obj.final_price.amount),
            }
        return money(obj.final_price.amount)

    @admin.display(description=_("Total"))
    def total_price_display(self, obj):
        if not hasattr(obj, "total_price"):
            return "-"
        return money(obj.total_price.amount)

    @admin.display(description=_("Discount"))
    def discount_info(self, obj):
        if hasattr(obj, "discount_percent") and obj.discount_percent > 0:
            return f"-{obj.discount_percent}%"
        return ""


@admin.register(Cart)
class CartAdmin(BaseModelAdmin):
    list_display = (
        "cart_owner_display",
        "cart_type",
        "cart_source",
        "activity_state",
        "items_summary",
        "price_summary",
        "last_activity",
        "created_at",
    )
    list_filter = (
        CartTypeFilter,
        ActivityStatusFilter,
        ("attribution__source_type", ChoicesDropdownFilter),
        CartSourceFilter,
        CheckoutStateFilter,
        ("last_activity", RangeDateTimeFilter),
        ("created_at", RangeDateTimeFilter),
        ("user", AutocompleteSelectFilter),
        TotalItemsFilter,
    )
    search_fields = (
        "id",
        "user__email",
        "user__username",
        "user__first_name",
        "user__last_name",
    )
    date_hierarchy = "last_activity"
    autocomplete_fields = ("user",)
    list_select_related = ["user"]
    readonly_fields = [
        "id",
        "created_at",
        "updated_at",
        "last_activity",
        "cart_summary",
        "financial_summary",
    ]

    fieldsets = (
        (
            _("Cart Owner"),
            {
                "fields": ("user",),
            },
        ),
        (
            _("Activity"),
            {
                "fields": ("last_activity", "created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
        (
            _("Summary"),
            {
                "fields": ("cart_summary", "financial_summary"),
                "classes": ("collapse",),
            },
        ),
    )

    inlines = [CartItemInline]

    def get_queryset(self, request):
        # ``price_summary`` reads ``cart.total_price`` → ``item.final_price``
        # → ``product.final_price`` → ``product.vat_value`` → ``product.vat``.
        # Without ``items__product__vat`` in the prefetch chain, every
        # cart-item product fetched its own VAT row, costing 89 queries
        # on a 12-cart page.
        return (
            super()
            .get_queryset(request)
            # Naming ``user`` here as well: Django applies
            # ``list_select_related`` only to a queryset with no
            # ``select_related`` of its own.
            .select_related("user", "attribution")
            .annotate(
                awaiting_order_id=awaiting_payment_order_id(),
                # The cutoff is read once per changelist query, not once
                # per row, so every row is judged against the same line.
                is_abandoned=ExpressionWrapper(
                    Q(last_activity__lt=abandoned_cutoff()),
                    output_field=BooleanField(),
                ),
            )
            .prefetch_related("items__product__vat")
        )

    @display(description=_("Owner"), header=True)
    def cart_owner_display(self, obj):
        if obj.user:
            return header_two_line(
                obj.user.full_name or obj.user.username, obj.user.email
            )
        return header_two_line(
            str(_("Guest")), _("Cart #%(id)s") % {"id": obj.id}
        )

    @display(description=_("Type"), label=CART_TYPE_VARIANT)
    def cart_type(self, obj):
        if obj.user:
            return "user", _("User")
        return "guest", _("Guest")

    @display(
        description=_("Cart source"),
        label=ORDER_SOURCE_TYPE_VARIANT,
        ordering="attribution__source",
    )
    def cart_source(self, obj):
        attribution = getattr(obj, "attribution", None)
        if attribution is None:
            return None
        return source_badge(attribution.source_type, attribution.source)

    @display(description=_("Activity"), label=ACTIVITY_STATE_VARIANT)
    def activity_state(self, obj):
        # Annotated by ``get_queryset`` with the line the filter and the
        # cleanup task use.
        if obj.is_abandoned:
            return "abandoned", _("Abandoned")
        return "active", _("Active")

    @admin.display(description=_("Items"))
    def items_summary(self, obj):
        return _("%(total)d items, %(unique)d unique") % {
            "total": obj.total_items,
            "unique": obj.total_items_unique,
        }

    @admin.display(description=_("Total"))
    def price_summary(self, obj):
        total_discount = obj.total_discount_value
        if getattr(total_discount, "amount", 0) > 0:
            return _("%(total)s (-%(discount)s saved)") % {
                "total": money(obj.total_price.amount),
                "discount": money(total_discount.amount),
            }
        return money(obj.total_price.amount)

    @admin.display(description=_("Cart Summary"))
    def cart_summary(self, obj):
        return _(
            "Items: %(items)d total, %(unique)d unique. Total price: "
            "%(price)s. Total discount: %(disc)s. VAT: %(vat)s. "
            "Last activity: %(last)s. Created: %(created)s."
        ) % {
            "items": obj.total_items,
            "unique": obj.total_items_unique,
            "price": money(obj.total_price.amount),
            "disc": money(obj.total_discount_value.amount),
            "vat": money(obj.total_vat_value.amount),
            "last": format_dt(obj.last_activity),
            "created": format_dt(obj.created_at),
        }

    @admin.display(description=_("Financial Summary"))
    def financial_summary(self, obj):
        savings_percent = 0.0
        if (
            getattr(obj.total_price, "amount", 0) > 0
            and getattr(obj.total_discount_value, "amount", 0) > 0
        ):
            # Both sides on the NET price: ``total_discount_value`` is the
            # markdown on it, so the base is the list net price.
            list_net = sum(
                item.quantity * item.product.price.amount
                for item in obj.get_items()
            )
            if list_net > 0:
                savings_percent = float(
                    obj.total_discount_value.amount / list_net * 100
                )

        return _(
            "Final total: %(final)s. Discounts: -%(disc)s. VAT: "
            "%(vat)s. Savings: %(savings).1f%%."
        ) % {
            "final": money(obj.total_price.amount),
            "disc": money(obj.total_discount_value.amount),
            "vat": money(obj.total_vat_value.amount),
            "savings": savings_percent,
        }


class CartItemForm(forms.ModelForm):
    def clean_cart(self):
        # The admin holds the transaction through save. A change to a
        # line already in this cart needs no extra place.
        cart = self.cleaned_data["cart"]
        if not cart.lock_row():
            raise forms.ValidationError(
                _("Cart not found"), code="cart_not_found"
            )
        if self.instance.cart_id != cart.pk and not has_room(cart):
            raise forms.ValidationError(
                _("A cart can hold up to %(limit)s different products."),
                code=CartLineLimit.default_code,
                params={"limit": settings.CART_MAX_LINES},
            )
        return cart


@admin.register(CartItem)
class CartItemAdmin(BaseModelAdmin):
    form = CartItemForm

    def lock_first(self, request, pk) -> None:
        # The line's own cart and the one it is given.
        chosen = request.POST.get("cart", "")
        Cart.lock_carts_of(
            CartItem.objects.filter(pk=pk),
            *([int(chosen)] if chosen.isdecimal() else []),
        )

    def delete_model(self, request, obj) -> None:
        if not CartLines.remove(CartItem.objects.filter(pk=obj.pk)):
            raise AlreadyGone

    def delete_queryset(self, request, queryset) -> None:
        CartLines.remove(queryset)

    date_hierarchy = "created_at"

    list_display = (
        "cart_info",
        "product_display",
        "quantity_display",
        "pricing_info",
        "discount_display",
        "created_at",
    )
    list_filter = (
        # AutocompleteSelectFilter populates the dropdown lazily via
        # /admin/autocomplete/ XHR only when the admin user types — it
        # does NOT pre-fetch every Cart / Product row on changelist
        # load. RelatedDropdownFilter previously fetched all rows and
        # rendered ``str(obj)`` for each, triggering ``Cart.__str__`` →
        # ``cart.items.all()`` (×197) and ``Product`` →
        # ``product.translations`` (×151) per-option chains — the
        # bulk of the 368-query / 3s wall cost on /admin/cart/cartitem/.
        # Requires search_fields on CartAdmin + ProductAdmin (both
        # already defined).
        ("cart", AutocompleteSelectFilter),
        ("product", AutocompleteSelectFilter),
        ("quantity", NumberRangeFilter),
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = (
        "cart__id",
        "cart__user__email",
        "cart__user__username",
        "product__translations__name",
    )
    list_select_related = ["cart", "cart__user", "product"]
    autocomplete_fields = ("cart", "product")
    readonly_fields = [
        "id",
        "created_at",
        "updated_at",
        "pricing_breakdown",
        "savings_info",
    ]

    fieldsets = (
        (
            _("Cart Item"),
            {
                "fields": ("cart", "product", "quantity"),
            },
        ),
        (
            _("Pricing Information"),
            {
                "fields": ("pricing_breakdown", "savings_info"),
                "classes": ("collapse",),
            },
        ),
        (
            _("System"),
            {
                "fields": ("id", "created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )

    actions = [
        "increase_quantity",
        "decrease_quantity",
        "remove_from_cart",
    ]

    def get_queryset(self, request):
        # ``product_display`` calls ``safe_translation_getter`` and
        # ``pricing_info`` reads ``obj.final_price`` → which walks
        # ``product.final_price → product.vat_value → product.vat``.
        # Without these, every row fires two extra queries — costing
        # 441 queries (766ms SQL, ~3s wall) on a typical changelist
        # page. ``product__vat`` is a FK chain so ``select_related``
        # (single join on the main query) is cheaper than prefetch.
        # Translations are a reverse relation, so prefetch is the
        # only option. Mirrors the ``CartAdmin`` fix in ``c18d45b9``.
        return (
            super()
            .get_queryset(request)
            .select_related("cart", "cart__user", "product", "product__vat")
            .prefetch_related("product__translations")
        )

    @admin.display(description=_("Cart"))
    def cart_info(self, obj):
        owner = (
            _("Guest")
            if not obj.cart.user
            else obj.cart.user.full_name or obj.cart.user.username
        )
        return _("Cart #%(id)s — %(owner)s") % {
            "id": obj.cart.id,
            "owner": owner,
        }

    @admin.display(description=_("Product"))
    def product_display(self, obj):
        name = obj.product.safe_translation_getter(
            "name", any_language=True
        ) or _("Unnamed Product")
        return f"{name} (ID: {obj.product.id})"

    @admin.display(description=_("Qty"))
    def quantity_display(self, obj):
        return f"x{obj.quantity}"

    @admin.display(description=_("Pricing"))
    def pricing_info(self, obj):
        if not (
            hasattr(obj, "price")
            and hasattr(obj, "final_price")
            and hasattr(obj, "total_price")
        ):
            return "-"
        if obj.price != obj.final_price:
            return _("%(price)s → %(final)s each — total %(total)s") % {
                "price": money(obj.price.amount),
                "final": money(obj.final_price.amount),
                "total": money(obj.total_price.amount),
            }
        return _("%(final)s each — total %(total)s") % {
            "final": money(obj.final_price.amount),
            "total": money(obj.total_price.amount),
        }

    @admin.display(description=_("Discount"))
    def discount_display(self, obj):
        if hasattr(obj, "discount_percent") and obj.discount_percent > 0:
            return f"-{obj.discount_percent}%"
        return ""

    @admin.display(description=_("Pricing Breakdown"))
    def pricing_breakdown(self, obj):
        return _(
            "Unit price: %(price)s. Final price: %(final)s. "
            "Quantity: %(qty)s. Total: %(total)s."
        ) % {
            "price": money(obj.price.amount),
            "final": money(obj.final_price.amount),
            "qty": obj.quantity,
            "total": money(obj.total_price.amount),
        }

    @admin.display(description=_("Savings"))
    def savings_info(self, obj):
        if obj.discount_percent > 0:
            return _(
                "Discount: %(percent)s%%. You save %(value)s per item "
                "(%(total)s total)."
            ) % {
                "percent": obj.discount_percent,
                "value": money(obj.discount_value.amount),
                "total": money(obj.total_discount_value.amount),
            }
        return _("No discounts applied")

    @action(
        description=_("Increase quantity by 1"),
        permissions=["change"],
        variant=ActionVariant.PRIMARY,
        icon="add",
    )
    def increase_quantity(self, request, queryset):
        with transaction.atomic():
            count = Cart.lock_carts_of(queryset).update(
                quantity=F("quantity") + 1
            )
        self.message_user(
            request,
            _("Quantity increased for %(count)d items.") % {"count": count},
        )

    @action(
        description=_("Decrease quantity by 1"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="remove",
    )
    def decrease_quantity(self, request, queryset):
        """Decrease only: a line at quantity 1 is left as it is. Taking it
        to 0 is removing it, which is "Remove from cart" and asks for
        ``delete``; STAFF hold ``change`` and no ``delete``."""
        with transaction.atomic():
            lines = Cart.lock_carts_of(queryset)
            at_one = lines.filter(quantity__lte=1).count()
            decreased = lines.filter(quantity__gt=1).update(
                quantity=F("quantity") - 1
            )
        if decreased:
            self.message_user(
                request,
                _("Quantity decreased for %(count)d items.")
                % {"count": decreased},
            )
        if at_one:
            # Point only to an action this user is offered: STAFF are not
            # offered "Remove from cart".
            if self.has_delete_permission(request):
                warning = _(
                    "%(count)d items at quantity 1 were left as they are. "
                    'Use "Remove from cart" to remove them.'
                )
            else:
                warning = _(
                    "%(count)d items at quantity 1 were left as they are. "
                    "Removing them needs a role that may delete cart items."
                )
            self.message_user(
                request,
                warning % {"count": at_one},
                level=messages.WARNING,
            )

    @action(
        description=_("Remove from cart"),
        permissions=["delete"],
        variant=ActionVariant.DANGER,
        icon="delete",
    )
    def remove_from_cart(self, request, queryset):
        count = CartLines.remove(queryset)
        self.message_user(
            request,
            _("%(count)d items were removed from carts.") % {"count": count},
        )
