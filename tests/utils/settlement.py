"""Settlement helpers for tests that drive a payment handler directly."""

from __future__ import annotations

from typing import TYPE_CHECKING

from order.payments.cart_clear import lock_cart_for_order_fields

if TYPE_CHECKING:
    from cart.models import Cart
    from order.models.order import Order


def locked_cart(order: Order) -> Cart | None:
    """The order's cart, locked as every settlement entry point locks it
    before the order row (#839); ``None`` when it has none."""
    return lock_cart_for_order_fields(
        user_id=order.user_id, metadata=order.metadata
    )
