"""The stock an order takes when it is created: the session reservations
reconciled against the cart, and the product rows locked in order."""

import logging

from order.exceptions import (
    StockReservationError,
)
from order.inventory.reservations import StockReservations
from order.inventory.stock import StockManager

logger = logging.getLogger(__name__)


class CheckoutStockConsumption:
    @classmethod
    def _consume_stock_for_order(cls, *, order, cart, cart_items, reservations):
        """Reconcile session reservations against the cart, then decrement
        physical stock exactly once per product.

        The cart is the source of truth for how much stock each product owes.
        For each product the session's reservations are converted to sale
        decrements up to the cart quantity (linking them to the order and
        keeping the audit trail); any surplus reservation is released, and any
        shortfall is decremented directly. This guards against duplicate
        reserve calls (double decrement), missing/expired reservations
        (skipped decrement), a reservation that now overshoots a reduced cart
        quantity, and oversell — none of which the previous
        convert-every-reservation loop caught.

        Must run inside the order-creation ``transaction.atomic`` block,
        after ``_lock_order_products`` has locked every product the order
        touches; ``convert_reservation_to_sale``/``decrement_stock`` then
        re-lock a row this transaction already holds, so an
        insufficient-stock product raises ``InsufficientStockError`` and
        rolls the order back. Products are walked in ascending pk order,
        the order the locks were taken in.

        Returns the list of converted reservation ids (stored on the order for
        parity with the cancel path).
        """
        needed: dict[int, int] = {}
        for cart_item in cart_items:
            needed[cart_item.product_id] = (
                needed.get(cart_item.product_id, 0) + cart_item.quantity
            )

        reservations_by_product: dict[int, list] = {}
        for reservation in reservations:
            reservations_by_product.setdefault(
                reservation.product_id, []
            ).append(reservation)

        converted_ids: list[int] = []

        def _release(reservation):
            try:
                StockReservations.release_reservation(reservation.id)
            except StockReservationError as exc:
                # Already consumed/released — nothing physical to undo.
                logger.debug(
                    "Reservation %s not released during checkout: %s",
                    reservation.id,
                    exc,
                )

        for product_id, quantity in sorted(needed.items()):
            covered = 0
            for reservation in reservations_by_product.pop(product_id, []):
                if covered >= quantity:
                    # Surplus hold (e.g. a duplicate reserve call) — free it.
                    _release(reservation)
                elif reservation.is_expired:
                    # An expired hold cannot be converted (convert_reservation_
                    # to_sale rejects expired reservations). Release it and let
                    # the shortfall decrement below take the amount still owed
                    # from physical stock — a lapsed TTL must not fail an
                    # otherwise-fulfillable checkout.
                    _release(reservation)
                elif covered + reservation.quantity <= quantity:
                    # Reservation fits within what is still owed — convert it.
                    StockReservations.convert_reservation_to_sale(
                        reservation_id=reservation.id, order_id=order.id
                    )
                    converted_ids.append(reservation.id)
                    covered += reservation.quantity
                else:
                    # Reservation overshoots the remaining need — release it
                    # and let the shortfall decrement below take the exact
                    # amount still owed.
                    _release(reservation)
            if covered < quantity:
                StockManager.decrement_stock(
                    product_id=product_id,
                    quantity=quantity - covered,
                    order_id=order.id,
                    reason=f"Order {order.id} created from cart {cart.uuid}",
                    # Checkout path: don't oversell the shortfall against
                    # inventory other sessions have actively reserved (G0284).
                    respect_reservations=True,
                )

        # Release reservations for products no longer in the cart.
        for _product_id, leftovers in sorted(reservations_by_product.items()):
            for reservation in leftovers:
                _release(reservation)

        return converted_ids

    @classmethod
    def _lock_order_products(
        cls, *, cart_items, reservations, promo_result, replaced
    ):
        """Lock every product the order is about to touch, in pk order.

        Called once, right after the cart lines are read and BEFORE the
        first ``OrderItem`` insert (see ``StockManager.lock_products`` for
        why that position matters). The set is everything the stock
        steps below will lock: the cart's lines, the cart session's
        reservations (a hold on a product no longer in the cart is
        released at checkout), the free-gift products, and what the orders
        this one replaces (*replaced*) put back.
        """
        StockManager.lock_products(
            {item.product_id for item in cart_items}
            | {reservation.product_id for reservation in reservations}
            | {gift.product.id for gift in promo_result.gift_items}
            | set(StockManager.units_held_by(order.pk for order in replaced))
        )
