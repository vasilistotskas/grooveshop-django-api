"""Putting the items of a past order back into the customer's cart."""

from __future__ import annotations

from typing import Any

from django.db import transaction

from cart.limits import require_new_line
from cart.models import Cart, CartItem
from cart.services import CartAttributionService
from order.checkout.attribution import (
    AttributionInput,
)
from order.checkout.attribution_service import OrderAttributionService
from order.inventory.reservations import StockReservations
from order.models.order import (
    Order,
)
from order.payments.unpaid_orders import ReplaceableOrders
from product.models import Product


class OrderReorder:
    @classmethod
    @transaction.atomic
    def reorder_to_cart(
        cls, order: Order, user, *, attribution: AttributionInput
    ) -> dict[str, Any]:
        """Add each item from a past order back into the user's active cart.

        Each product is judged by the cart's own rule
        (``Product.is_purchasable`` and ``StockReservations.units_for_cart``),
        read once for the whole order. Items that cannot be bought or have no
        units available are recorded in ``skipped_items`` (reasons
        ``inactive`` and ``out_of_stock``) rather than rejecting the whole
        reorder. The cart line (existing quantity plus the reordered one) is
        capped at the units this cart can have; a shortfall is reported with
        reason ``partial``. A cart with no room for one of the order's new
        products refuses the whole reorder (``CartLineLimit``) and stays as
        it was.

        A reorder that fills an empty cart is the cart's first touch,
        recorded from ``attribution`` (the request's own signals: a
        reorder carries no storefront capture).
        """

        cart, _created = Cart.objects.get_or_create(user=user)
        # Serialise reorders into one cart: each would otherwise read "no
        # line yet" for a product and the second insert would break the
        # one-line-per-product constraint.
        cart = Cart.objects.select_for_update().get(pk=cart.pk)

        items = list(order.items.select_related("product").all())
        existing_by_product = (
            {
                line.product_id: line
                for line in CartItem.objects.filter(
                    cart=cart,
                    product_id__in=[item.product_id for item in items],
                )
            }
            if items
            else {}
        )
        requested_by_product: dict[int, int] = {}
        for item in items:
            requested_by_product[item.product_id] = (
                requested_by_product.get(item.product_id, 0) + item.quantity
            )
        asked: list[tuple[Product, int]] = []
        seen_products: set[int] = set()
        for item in items:
            product = item.product
            if product.pk in seen_products:
                continue
            seen_products.add(product.pk)
            if product.is_purchasable:
                in_cart = (
                    existing_by_product[product.pk].quantity
                    if product.pk in existing_by_product
                    else 0
                )
                asked.append(
                    (product, in_cart + requested_by_product[product.pk])
                )
        units = (
            StockReservations.units_for_cart(
                cart,
                asked,
                replaceable=ReplaceableOrders(cart),
            )
            if asked
            else {}
        )

        added: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        touch = OrderAttributionService.classify_for_store(attribution)
        captured = False

        for item in items:
            product = item.product
            requested = item.quantity

            if not product.is_purchasable:
                skipped.append(
                    {
                        "product_id": product.id,
                        "requested_quantity": requested,
                        "added_quantity": 0,
                        "reason": "inactive",
                    }
                )
                continue

            available = units[product.pk]
            if available <= 0:
                skipped.append(
                    {
                        "product_id": product.id,
                        "requested_quantity": requested,
                        "added_quantity": 0,
                        "reason": "out_of_stock",
                    }
                )
                continue

            existing = existing_by_product.get(product.pk)
            # Cap the MERGED line at the units this cart can have, as
            # add-to-cart and the guest→user cart merge do; a line already
            # holding it all takes nothing more and is never reduced.
            in_cart = existing.quantity if existing else 0
            to_add = max(0, min(requested, available - in_cart))

            entry = {
                "product_id": product.id,
                "requested_quantity": requested,
                "added_quantity": to_add,
                "reason": "partial" if to_add < requested else "",
            }
            if to_add < requested:
                skipped.append(entry)
            if to_add == 0:
                continue

            # A capacity refusal rolls the whole reorder back, including
            # any earlier increments, so it is safe to try again.
            if existing is None:
                require_new_line(cart)
            if not captured:
                CartAttributionService.capture(cart, touch)
                captured = True

            if existing:
                existing.quantity += to_add
                existing.save(update_fields=["quantity"])
            else:
                existing_by_product[product.pk] = CartItem.objects.create(
                    cart=cart, product=product, quantity=to_add
                )
            added.append(entry)

        return {
            "cart_id": cart.id,
            "added_items": added,
            "skipped_items": skipped,
        }
