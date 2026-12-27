"""The one place a shopper's request writes a cart's lines, and the rules it
writes them by: an add, a change of quantity, a removal and a whole new list
(``cart.views.item``).

Each write checks before it writes and refuses with a DRF ``ValidationError``,
so no caller can write a line it did not check. The two other writers have
rules of their own: a merge and "order again" put in what fits instead of
refusing (``CartService.merge_carts``, ``order.lifecycle.reorder``).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import NamedTuple
from uuid import UUID

from django.db import transaction
from django.db.models import F
from django.utils.translation import gettext as _
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail
from rest_framework.settings import api_settings

from cart.limits import quantity_refusal, require_new_line
from cart.models import Cart, CartItem
from cart.services import CartAttributionService
from order.checkout.attribution import ClassifiedAttribution
from order.inventory.reservations import StockReservations
from order.payments.unpaid_orders import ReplaceableOrders
from product.models.product import Product


class WantedLine(NamedTuple):
    """A line of the list a cart is to hold."""

    product_id: int
    quantity: int


#: Why lines of a list are refused: the line's place in it, then the field.
type LineRefusals = dict[int, dict[str, list[ErrorDetail]]]


def _refuse(why: ErrorDetail) -> serializers.ValidationError:
    return serializers.ValidationError(
        {api_settings.NON_FIELD_ERRORS_KEY: [why]}, code=why.code
    )


def _unavailable(product: Product) -> ErrorDetail | None:
    if product.is_purchasable:
        return None
    return ErrorDetail(
        _("Product '{product_name}' is not available.").format(
            product_name=product.safe_translation_getter(
                "name", any_language=True
            ),
        ),
        code="product_unavailable",
    )


def _unknown_product(product_id: int) -> ErrorDetail:
    """What an add says of an id that names no product."""
    messages = serializers.PrimaryKeyRelatedField.default_error_messages
    return ErrorDetail(
        messages["does_not_exist"].format(pk_value=product_id),
        code="does_not_exist",
    )


class CartLines:
    """Writes the lines of *cart*.

    The caller holds the cart's row lock through the write
    (``CartService.lock_cart``); :meth:`remove` takes it itself.
    """

    def __init__(self, cart: Cart) -> None:
        self.cart = cart
        self._unpaid = ReplaceableOrders(cart)

    def add(
        self,
        product: Product,
        quantity: int,
        *,
        touch: ClassifiedAttribution,
        impression_id: UUID | None = None,
    ) -> CartItem:
        """Add *quantity* units of *product*, to the line that holds it or as
        a new one. *touch* is the cart's source when it holds no lines."""
        if why := _unavailable(product):
            raise _refuse(why)
        held = (
            CartItem.objects.filter(cart=self.cart, product=product)
            .values_list("quantity", flat=True)
            .first()
        )
        if held is None:
            require_new_line(self.cart)
        # Adding stacks, so the line's new total is what is judged.
        self._require_stock(product, (held or 0) + quantity)

        CartAttributionService.capture(self.cart, touch)
        # Atomic upsert: the previous filter().first()→create() was a
        # check-then-act race — two concurrent add-to-cart calls for the same
        # product both saw "no row" and both INSERTed, so the second 500'd on
        # the (cart, product) unique constraint. get_or_create absorbs that
        # collision and the F() increment adds the quantity race-free (G0091).
        # The strip impression this add came from, if any. The latest
        # add wins on an existing line: it is the action that carried it.
        item, created = CartItem.objects.get_or_create(
            cart=self.cart,
            product=product,
            defaults={
                "quantity": quantity,
                "recommendation_impression_id": impression_id,
            },
        )
        if not created:
            stacked: dict = {"quantity": F("quantity") + quantity}
            if impression_id is not None:
                stacked["recommendation_impression_id"] = impression_id
            CartItem.objects.filter(pk=item.pk).update(**stacked)
            item.refresh_from_db(
                fields=["quantity", "recommendation_impression_id"]
            )
        return item

    def change(
        self,
        line: CartItem,
        quantity: int,
        *,
        impression_id: UUID | None = None,
    ) -> CartItem:
        """Set the units of *line*, one of this cart's."""
        # Keeping or lowering a quantity asks for no unit the line did not
        # already have, so it is never refused for stock.
        if quantity > line.quantity:
            self._require_stock(line.product, quantity)
        line.quantity = quantity
        # A quantity bump that came from a strip carries its impression
        # the same way an add does; an update without one leaves the
        # line's attribution as it was.
        if impression_id is not None:
            line.recommendation_impression_id = impression_id
        line.save()
        return line

    def remove(self, line: CartItem) -> bool:
        """Remove *line*, read from this cart, under the cart's row lock.
        Returns whether it was there to remove.

        A merge (``CartService.merge_carts``) reads this cart's lines more
        than once and holds the same lock, so a removal comes before all of
        it or after. After it, a line that moved keeps its row and is
        removed from the joined cart; one added to a line the joined cart
        already had is gone, its units part of that line: ``False``, for the
        caller to say so rather than report a product removed that is still
        there.
        """
        with transaction.atomic():
            self.cart.lock_row()
            return bool(self._delete([line.pk]))

    def replace(
        self, wanted: Sequence[WantedLine], *, touch: ClassifiedAttribution
    ) -> None:
        """Make *wanted* the whole list of the cart, or change nothing.

        Every line is judged first, by the rules of the write it amounts to:
        an add, a change of quantity, or nothing for a line that stays as it
        is. One refusal refuses the list, with every refused line named
        (:data:`LineRefusals`, under ``items``). How long a list may be is
        judged where it is read (``cart.limits.require_list``).

        A line that stays keeps its row: its id, the price it was added at
        and the suggestion it came from. The cart keeps its source while it
        held lines, though none of them stay: *touch* is recorded before any
        line goes, and only for a list that fills an empty cart.
        """
        # Locked as well as the cart: the admin's actions on lines write them
        # without it. In pk order, as a settlement takes them.
        held = {
            line.product_id: line
            for line in CartItem.objects.select_for_update(of=("self",))
            .filter(cart=self.cart)
            .order_by("pk")
        }
        asking = [
            line.product_id
            for line in wanted
            if line.product_id not in held
            or line.quantity > held[line.product_id].quantity
        ]
        products = {
            product.pk: product
            for product in Product.objects.filter(pk__in=asking)
            .select_related("vat")
            .prefetch_related("translations")
        }
        if refused := self._refusals(wanted, held=held, products=products):
            errors = {"items": refused}
            raise serializers.ValidationError(errors)
        quantities = dict(wanted)

        if quantities:
            CartAttributionService.capture(self.cart, touch)
        self._delete(
            line.pk
            for line in held.values()
            if line.product_id not in quantities
        )
        for product_id, line in held.items():
            if quantities.get(product_id, line.quantity) != line.quantity:
                line.quantity = quantities[product_id]
                line.save(update_fields=["quantity", "updated_at"])
        # In product order: each insert takes a lock on its product's row for
        # its foreign key, and a checkout locks the same rows in that order.
        added = [
            products[product_id]
            for product_id in sorted(quantities.keys() - held.keys())
        ]
        prices = self.cart.unit_prices_of(added)
        for product in added:
            CartItem.objects.create(
                cart=self.cart,
                product=product,
                quantity=quantities[product.pk],
                price_at_add=prices[product.pk],
            )

    @staticmethod
    def _delete(pks: Iterable[int]) -> int:
        deleted, _per_model = CartItem.objects.filter(pk__in=list(pks)).delete()
        return deleted

    def _refusals(
        self,
        wanted: Sequence[WantedLine],
        *,
        held: Mapping[int, CartItem],
        products: Mapping[int, Product],
    ) -> LineRefusals:
        refused: LineRefusals = {}
        # Asks for units the cart does not hold: judged by the stock, all at
        # once.
        asking: dict[int, tuple[Product, int]] = {}
        named: set[int] = set()
        for place, (product_id, quantity) in enumerate(wanted):
            line = held.get(product_id)
            product = products.get(product_id)
            if product_id in named:
                refused[place] = {
                    "product": [
                        ErrorDetail(
                            _("The product is in the list more than once."),
                            code="duplicate_product",
                        )
                    ]
                }
            elif why := quantity_refusal(quantity):
                refused[place] = {"quantity": [why]}
            elif line is not None and quantity <= line.quantity:
                pass  # Kept or lowered: no unit it did not already have.
            elif product is None:
                refused[place] = {"product": [_unknown_product(product_id)]}
            elif line is None and (why := _unavailable(product)):
                refused[place] = {"product": [why]}
            else:
                asking[place] = (product, quantity)
            named.add(product_id)
        beyond = self._beyond_stock(asking.values())
        for place, (product, _quantity) in asking.items():
            if why := beyond.get(product.pk):
                refused[place] = {"quantity": [why]}
        return refused

    def _require_stock(self, product: Product, quantity: int) -> None:
        if why := self._beyond_stock([(product, quantity)]).get(product.pk):
            raise _refuse(why)

    def _beyond_stock(
        self, asked: Collection[tuple[Product, int]]
    ) -> dict[int, ErrorDetail]:
        """Which products the shopper cannot have in the quantity asked, by
        product id, and why.

        What the cart's own unpaid orders took is the cart's again, by the
        checkout's rule (``ReplaceableOrders``): the next checkout replaces
        them. What other carts hold is not
        (``CheckoutValidation.validate_cart_for_checkout``). Both are read
        only when the stock alone does not suffice, once for all of them.
        Best-effort UX gate; the authoritative oversell guard is
        ``StockReservations.reserve_stock``.
        """
        short = [
            (product, quantity)
            for product, quantity in asked
            if quantity > product.stock
        ]
        if not short:
            return {}
        unreserved = StockReservations.get_available_stocks(
            [product.pk for product, _quantity in short],
            exclude_session_id=str(self.cart.uuid),
        )
        refused: dict[int, ErrorDetail] = {}
        for product, quantity in short:
            # Never less than the stock, up to which nothing is refused here.
            available = max(
                product.stock,
                unreserved[product.pk] + self._unpaid.units.get(product.pk, 0),
            )
            if quantity > available:
                refused[product.pk] = ErrorDetail(
                    _(
                        "Not enough stock for '{product_name}'. Available: {product_stock}, Requested: {quantity}"
                    ).format(
                        product_name=product.safe_translation_getter(
                            "name", any_language=True
                        ),
                        product_stock=available,
                        quantity=quantity,
                    ),
                    code="insufficient_stock",
                )
        return refused
