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
from order.models.order import (
    Order,
)


class OrderReorder:
    @classmethod
    @transaction.atomic
    def reorder_to_cart(
        cls, order: Order, user, *, attribution: AttributionInput
    ) -> dict[str, Any]:
        """Add each item from a past order back into the user's active cart.

        Items with insufficient stock or inactive products are recorded in
        `skipped_items` rather than rejecting the whole reorder. The cart
        line (existing quantity plus the reordered one) is capped at
        current stock; a shortfall is reported with reason ``partial``.
        A cart with no room for one of the order's new products refuses the
        whole reorder (``CartLineLimit``) and stays as it was.

        A reorder that fills an empty cart is the cart's first touch,
        recorded from ``attribution`` (the request's own signals: a
        reorder carries no storefront capture).
        """

        cart, _created = Cart.objects.get_or_create(user=user)
        # Serialise reorders into one cart: each would otherwise read "no
        # line yet" for a product and the second insert would break the
        # one-line-per-product constraint. Lines stay locked below too,
        # because the admin's line actions write them without this lock.
        cart = Cart.objects.select_for_update().get(pk=cart.pk)

        added: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        touch = OrderAttributionService.classify_for_store(attribution)
        captured = False

        for item in order.items.select_related("product").all():
            product = item.product
            requested = item.quantity

            if not getattr(product, "active", True):
                skipped.append(
                    {
                        "product_id": product.id,
                        "requested_quantity": requested,
                        "added_quantity": 0,
                        "reason": "inactive",
                    }
                )
                continue

            available = getattr(product, "stock", 0) or 0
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

            existing = (
                CartItem.objects.select_for_update()
                .filter(cart=cart, product=product)
                .first()
            )
            # Cap the MERGED line at stock, as add-to-cart and the
            # guest→user cart merge do; a line already holding it all
            # takes nothing more and is never reduced.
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
                CartItem.objects.create(
                    cart=cart, product=product, quantity=to_add
                )
            added.append(entry)

        return {
            "cart_id": cart.id,
            "added_items": added,
            "skipped_items": skipped,
        }
