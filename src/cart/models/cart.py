from collections.abc import Collection, Iterable, Mapping
from decimal import Decimal
from typing import Any, cast

from django.conf import settings
from django.contrib.postgres.indexes import BTreeIndex
from django.db import models, transaction
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from djmoney.money import Money

from cart.managers.cart import CartManager
from cart.models.checkout_visit import CheckoutVisit
from cart.models.item import CartItem
from core.models import TimeStampMixinModel, UUIDModel
from order.accounting.taxation import split_gross
from shipping.utils import compute_total_weight_grams
lazy from b2b.services import B2BPricingContext
lazy from product.models.product import Product
lazy from promotion.models import CartPromotionCode


class Cart(TimeStampMixinModel, UUIDModel):
    id = models.BigAutoField(primary_key=True)
    user = models.ForeignKey(
        "user.UserAccount",
        related_name="cart",
        null=True,
        blank=True,
        default=None,
        on_delete=models.CASCADE,
        verbose_name=_("User"),
    )
    last_activity = models.DateTimeField(_("Last Activity"), auto_now=True)
    products_left_out = models.BooleanField(
        _("Products left out"),
        default=False,
        db_default=False,
        editable=False,
        help_text=_(
            "Another cart was added to this one and not all of its products "
            "fit. The customer is told once, with the cart they see next."
        ),
    )

    objects: CartManager = CartManager()
    items: RelatedManager[CartItem]
    applied_codes: RelatedManager[CartPromotionCode]
    #: The buyer's group prices (``B2BPricingService.bind_cart``). A cart at
    #: retail prices does not have the attribute.
    _b2b_pricing: B2BPricingContext

    class Meta(TypedModelMeta):
        verbose_name = _("Cart")
        verbose_name_plural = _("Carts")
        ordering = ["-created_at"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["user"], name="cart_user_ix"),
            BTreeIndex(fields=["last_activity"], name="cart_last_activity_ix"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["user"], name="unique_user_cart"),
        ]

    def __str__(self):
        count = self.total_items
        if self.user:
            return ngettext(
                "Cart for %(user)s - %(count)s item - Total: %(total)s",
                "Cart for %(user)s - %(count)s items - Total: %(total)s",
                count,
            ) % {"user": self.user, "count": count, "total": self.total_price}
        return ngettext(
            "Guest cart %(id)s - %(count)s item - Total: %(total)s",
            "Guest cart %(id)s - %(count)s items - Total: %(total)s",
            count,
        ) % {"id": self.id, "count": count, "total": self.total_price}

    def refresh_last_activity(self):
        # Use UPDATE to touch only last_activity — avoids triggering
        # pre_save/post_save signals and saves all other fields.
        stamp = timezone.now()
        Cart.objects.filter(pk=self.pk).update(last_activity=stamp)
        self.last_activity = stamp

    def lock_row(self) -> bool:
        """Lock this cart's row until the caller's transaction ends. Returns
        whether the cart is still there.

        Whatever writes a shopper's cart lines calls this before it takes any
        line: a merge (``CartService.merge_carts``) and checkout lock the
        cart, then its lines, so a write that took a line first deadlocks
        with them, and one that never took the cart changes a line they have
        already counted.
        """
        return bool(self.lock_rows(self.pk))

    @staticmethod
    def lock_rows(*pks: int) -> list[int]:
        """Lock the rows of these carts, always in one order. Returns those
        that are there."""
        return list(
            Cart.objects.select_for_update()
            .filter(pk__in=pks)
            .order_by("pk")
            .values_list("pk", flat=True)
        )

    @staticmethod
    def lock_rows_of_accounts(account_pks: Iterable[int]) -> None:
        """Lock the rows of these accounts' carts, before the accounts are
        deleted: the cascade takes a cart's lines before the cart
        (``lock_row``)."""
        list(
            Cart.objects.select_for_update()
            .filter(user_id__in=account_pks)
            .order_by("pk")
            .values_list("pk", flat=True)
        )

    @staticmethod
    def lock_carts_of(
        lines: QuerySet[CartItem], *others: int
    ) -> QuerySet[CartItem]:
        """Lock the rows of the carts that hold *lines*, and of *others*,
        before a caller that names lines and not a cart writes them
        (``lock_row``). Returns the lines to write: those *lines* named when
        this began, by their ids. *lines* read again could hold one added
        since, in a cart that is not locked.

        A merge can move a line while this waits for it. Two carts are only
        ever locked together, in one order, so the locks it has are given back
        (a rollback to the savepoint releases them) and all are taken anew.
        """
        named = CartItem.objects.filter(
            pk__in=list(lines.values_list("pk", flat=True))
        )
        holding = named.order_by().values_list("cart_id", flat=True)
        while True:
            carts = set(holding.all())
            before = transaction.savepoint_create()
            Cart.lock_rows(*carts, *others)
            if carts.issuperset(holding.all()):
                transaction.savepoint_commit(before)
                return named
            transaction.savepoint_rollback(before)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        # The lines go before the cart: its row is taken first (``lock_row``).
        with transaction.atomic():
            self.lock_row()
            return super().delete(*args, **kwargs)

    def take_lines(self, quantities: Mapping[int, int]) -> bool:
        """Take *quantities* (product id -> units) out of this cart, and
        delete the cart if that empties it. Returns whether it was deleted.

        The caller holds the cart's row lock (settlement locks the cart
        before the order, as checkout does). Each line loses at most what
        it holds, and a product the cart does not hold finds nothing to
        take; what the shopper added beyond *quantities* stays theirs.
        Both reads query the database: a prefetched ``items`` would answer
        from its cache and keep a cart this emptied.
        """
        lines = CartItem.objects.filter(cart=self)
        if quantities:
            for item in (
                lines.select_for_update(of=("self",))
                .filter(product_id__in=quantities)
                .order_by("pk")
            ):
                take = quantities[item.product_id]
                if item.quantity > take:
                    item.quantity -= take
                    item.save(update_fields=["quantity"])
                else:
                    item.delete()

        if lines.exists():
            return False
        self.delete()
        return True

    def get_items(self):
        """Get cart items with optimized prefetching to avoid N+1 queries."""
        # If items are already prefetched, use them directly
        if "items" in getattr(self, "_prefetched_objects_cache", {}):
            return self.items.all()
        # Otherwise, fetch with optimized prefetching
        return (
            self.items.select_related("product__category", "product__vat")
            .prefetch_related("product__translations")
            .all()
        )

    def unit_price_of(self, product: Product) -> Money:
        """What one unit of ``product`` costs in this cart, before
        promotions: the group's price while wholesale pricing is bound
        (``B2BPricingService.bind_cart``), else the shelf price. The price
        of a line the cart holds and of one it does not hold yet.
        """
        context = getattr(self, "_b2b_pricing", None)
        if context is not None:
            return context.price_for(product).final
        return Money(product.final_price.amount, settings.DEFAULT_CURRENCY)

    def unit_prices_of(self, products: Collection[Product]) -> dict[int, Money]:
        """:meth:`unit_price_of` of several products, by product id, their
        group prices read in one query."""
        context = getattr(self, "_b2b_pricing", None)
        if context is not None:
            context.resolve_all(products)
        return {product.pk: self.unit_price_of(product) for product in products}

    @property
    def total_price(self) -> Money:
        # Use prefetched items if available
        items = (
            self.items.all()
            if "items" in getattr(self, "_prefetched_objects_cache", {})
            else self.get_items()
        )
        total = sum(item.total_price.amount for item in items)
        return Money(total, settings.DEFAULT_CURRENCY)

    @property
    def total_discount_value(self) -> Money:
        # Use prefetched items if available
        items = (
            self.items.all()
            if "items" in getattr(self, "_prefetched_objects_cache", {})
            else self.get_items()
        )
        total = sum(item.total_discount_value.amount for item in items)
        return Money(total, settings.DEFAULT_CURRENCY)

    @property
    def total_vat_value(self) -> Money:
        """VAT contained in ``total_price``, before any promotion."""
        return self.vat_after_discount({})

    def vat_after_discount(
        self, line_discounts: Mapping[int, Decimal]
    ) -> Money:
        """VAT owed once ``line_discounts`` are taken off the line prices.

        Line prices are what the shopper pays (markdown included), so VAT
        is backed out of them; a price discount granted at the time of
        sale reduces the taxable base of the lines it was granted on, so
        each line's gross is reduced by its own share
        (``CartDiscountResult.line_discounts``, cart item pk -> amount)
        exactly as the invoice reads it from the order's snapshots — see
        ``order.checkout.discounts`` and ``order.accounting.taxation``, whose per-line rounding
        this shares. Never pass a gift card here: it is a means of payment
        and leaves VAT untouched.
        """
        # Use prefetched items if available
        items = list(
            self.items.all()
            if "items" in getattr(self, "_prefetched_objects_cache", {})
            else self.get_items()
        )
        total = sum(
            (
                split_gross(
                    item.total_price.amount
                    - line_discounts.get(item.pk, Decimal(0)),
                    Decimal(item.vat_percent),
                )[1]
                for item in items
            ),
            Decimal(0),
        )
        return Money(total, settings.DEFAULT_CURRENCY)

    @property
    def total_items(self) -> int:
        """
        Return the total quantity of all items in the cart.

        Uses annotated value if available (from optimized queryset),
        otherwise calculates from items.
        """
        if hasattr(self, "_total_quantity"):
            return cast(int, self._total_quantity) or 0
        # Use prefetched items if available
        items = (
            self.items.all()
            if "items" in getattr(self, "_prefetched_objects_cache", {})
            else self.get_items()
        )
        return sum(item.quantity for item in items)

    @property
    def total_items_unique(self) -> int:
        """
        Return the number of unique items in the cart.

        Uses annotated value if available (from optimized queryset),
        otherwise queries the database.
        """
        if hasattr(self, "_items_count"):
            return cast(int, self._items_count) or 0
        return self.items.count()

    @property
    def checkout_reminder_requested(self) -> bool:
        """Whether a guest ticked the checkout's box for this cart and did
        not take it back. It never says whether a reminder will go out.

        Uses the annotated value if available (from optimized queryset),
        otherwise queries the database.
        """
        if hasattr(self, "_reminder_requested"):
            return cast(bool, self._reminder_requested)
        return CheckoutVisit.objects.consented().filter(cart=self).exists()

    @property
    def total_weight_grams(self) -> int:
        """Total cart weight in grams across all line items.

        Used by the checkout shipping-quote call so ACS live pricing
        can quote against the actual weight bracket. Wraps the
        canonical ``shipping.utils.compute_total_weight_grams`` so a
        carrier registry change propagates here automatically.
        """
        items = (
            self.items.all()
            if "items" in getattr(self, "_prefetched_objects_cache", {})
            else self.get_items()
        )
        return compute_total_weight_grams(
            (item.product, item.quantity) for item in items
        )
