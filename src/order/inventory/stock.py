from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from core.store_settings import store_setting
from order.enum.stock_log_reason import StockLogReason
from order.exceptions import (
    CartStockUnavailableError,
    InsufficientStockError,
    ProductNotFoundError,
    StockReservationError,
)
from order.models import StockLog, StockReservation
from product.models import Product
from tenant.staff_actors import staff_id

if TYPE_CHECKING:
    from cart.models import Cart


def validate_reservation_ttl_minutes_setting(value: object) -> bool:
    """django-extra-settings validator for ``STOCK_RESERVATION_TTL_MINUTES``.

    A reservation that expires on creation (or before it) would hand the
    stock straight back while the shopper is still checking out.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class StockManager:
    """
    Manages product stock with atomic operations and reservations.

    This class provides methods for:
    - Reserving stock during checkout (with TTL)
    - Releasing reservations (on abandonment or expiration)
    - Converting reservations to permanent decrements (on payment success)
    - Direct stock decrements/increments (for admin operations)
    - Calculating available stock (excluding active reservations)
    - Cleaning up expired reservations

    All operations use database-level locking (SELECT FOR UPDATE) to prevent
    race conditions and ensure atomicity.
    """

    # How many expired reservations one cleanup transaction handles.
    # Bounded so a backlog cannot exceed `statement_timeout` (30s) or
    # `idle_in_transaction_session_timeout` (10s) and roll the whole
    # sweep back, leaving the backlog to grow forever.
    CLEANUP_BATCH_SIZE = 500

    @classmethod
    def get_reservation_ttl_minutes(cls) -> int:
        """The store's ``STOCK_RESERVATION_TTL_MINUTES``.

        Raises ``ValueError`` naming the setting when it is not a
        positive whole number. The admin refuses one, but the ORM,
        seeders and migrations write it unchecked, and a reservation
        that expires on creation would let the same stock be sold
        twice; refusing to reserve is the safe answer, not a guess.
        """
        ttl = store_setting("STOCK_RESERVATION_TTL_MINUTES")
        if not validate_reservation_ttl_minutes_setting(ttl):
            raise ValueError(
                "STOCK_RESERVATION_TTL_MINUTES setting is not a positive "
                f"whole number of minutes: {ttl!r}"
            )
        return ttl

    @classmethod
    def lock_products(cls, product_ids: Iterable[int]) -> None:
        """Lock every product row, once, in ascending pk order.

        A transaction that takes MORE THAN ONE product lock must take them
        all through here, first. ``Product`` rows are the one resource
        two checkouts, a cancel and a cart reservation fight over, and
        PostgreSQL only breaks the resulting cycle by aborting one of
        them. A cycle needs two transactions taking the same rows in
        different orders, so one global order (the primary key) rules it
        out. ``ORDER BY id`` puts the lock step above the sort in the
        plan, so the rows are locked in that order.

        It has to come BEFORE the first insert that carries a foreign
        key to ``product`` (``OrderItem``, ``StockLog``): PostgreSQL takes
        ``FOR KEY SHARE`` on the referenced row for every such insert,
        and ``FOR KEY SHARE`` conflicts with ``FOR UPDATE``. Two
        transactions that each hold it on a shared product and then ask
        for ``FOR UPDATE`` wait for each other, whatever order the
        ``FOR UPDATE`` statements come in.

        Every later ``select_for_update`` on one of these rows (the per-
        product locks inside ``reserve_stock``, ``decrement_stock`` and
        friends) re-locks what this transaction already holds and cannot
        block.

        ``of=("self",)`` and ``values_list`` keep the statement to the
        product table: a join would lock the joined rows too, in an order
        of its own.
        """
        ids = sorted(set(product_ids))
        if not ids:
            return
        list(
            Product.objects.filter(pk__in=ids)
            .order_by("pk")
            .select_for_update(of=("self",))
            .values_list("pk", flat=True)
        )

    @classmethod
    @transaction.atomic
    def reserve_stock(
        cls,
        product_id: int,
        quantity: int,
        session_id: str,
        user_id: int | None = None,
    ) -> StockReservation:
        """
        Reserve stock for one product.

        Counts EVERY active hold, the caller's own included. A cart reserves
        through ``reserve_cart_stock``, which replaces its holds first.

        Creates a temporary stock reservation that lasts the store's
        ``STOCK_RESERVATION_TTL_MINUTES`` (:meth:`get_reservation_ttl_minutes`).
        Uses SELECT FOR UPDATE to prevent race conditions when multiple customers
        attempt to reserve the same product simultaneously.

        The available stock is calculated as:
            total_stock - sum(active_reservations.quantity)

        Where active reservations are those that are:
        - Not consumed (consumed=False)
        - Not expired (expires_at > now)

        Args:
            product_id: ID of the product to reserve
            quantity: Number of units to reserve
            session_id: Cart UUID or session identifier for tracking
            user_id: Optional user ID (None for guest users)

        Returns:
            StockReservation: The created reservation object

        Raises:
            ProductNotFoundError: If product doesn't exist
            InsufficientStockError: If not enough stock available
            ValueError: If quantity is not positive

        Example:
            >>> reservation = StockManager.reserve_stock(
            ...     product_id=123,
            ...     quantity=2,
            ...     session_id="cart-uuid-123",
            ...     user_id=456
            ... )
            >>> print(reservation.expires_at)
            2024-01-15 10:30:00+00:00  # TTL minutes from now (configurable)
        """
        # Validate quantity
        if quantity <= 0:
            raise ValueError("Quantity must be positive")

        # Lock the product row to prevent concurrent modifications
        # This ensures atomicity and prevents race conditions
        try:
            product = Product.objects.select_for_update().get(id=product_id)
        except Product.DoesNotExist:
            raise ProductNotFoundError(product_id=product_id)

        now = timezone.now()
        available_stock = cls._free_units(product, now)

        # Validate sufficient stock
        if available_stock < quantity:
            raise InsufficientStockError(
                product_id=product_id,
                available=available_stock,
                requested=quantity,
            )

        # Calculate expiration time using dynamic TTL from settings
        ttl_minutes = cls.get_reservation_ttl_minutes()
        expires_at = now + timedelta(minutes=ttl_minutes)

        # Create the reservation
        reservation = StockReservation.objects.create(
            product=product,
            quantity=quantity,
            reserved_by_id=user_id,
            session_id=session_id,
            expires_at=expires_at,
            consumed=False,
        )

        # Log the reservation operation for audit trail
        StockLog.objects.create(
            product=product,
            order=None,  # No order yet during reservation
            operation_type=StockLog.OPERATION_RESERVE,
            quantity_delta=-quantity,  # Negative because stock is being reserved
            stock_before=product.stock,
            stock_after=product.stock,  # Physical stock unchanged during reservation
            reason=f"Stock reserved for session {session_id}",
            performed_by_id=user_id,
        )

        return reservation

    @staticmethod
    def _free_units(product: Product, now: datetime) -> int:
        """The product's stock no live hold takes, read with the holds
        locked: PostgreSQL drops FOR UPDATE from an aggregate, so they are
        summed here rather than by the database. The caller holds the
        product's row lock."""
        active_reservations = (
            StockReservation.objects.select_for_update().filter(
                product=product, consumed=False, expires_at__gt=now
            )
        )
        return product.stock - sum(r.quantity for r in active_reservations)

    @classmethod
    @transaction.atomic
    def reserve_cart_stock(
        cls,
        cart: Cart,
        quantities: Mapping[int, int],
    ) -> list[StockReservation]:
        """
        Make the cart's holds exactly ``quantities``, replacing its old ones.

        A session (cart) owns one set of holds. In a single transaction this
        locks every product the old or the new set touches (``lock_products``,
        pk order), releases ALL of the session's unconsumed holds, expired
        ones included, through ``release_reservation`` (so each leaves its
        ``StockLog`` line), then reserves the new quantities. The cart's own
        previous holds therefore never count against it, a retry is
        idempotent, and a line that changed or left the cart is freed in the
        same step. Holds of other sessions count as before, so two carts
        still exclude each other for the last unit.

        Any checkout places a new order unless it is one already placed,
        and only the order's creation can tell (the resume compares the
        whole checkout): so it is held in full against the stock as it is,
        the earlier order keeping its own units, and nobody takes what a
        new order needs before it is created. A cart placed for exactly
        these lines by one of its unpaid orders
        (``order.checkout.resume.lines_of_an_unpaid_order``) is never
        refused for the units that order took: it holds what is free, up
        to its lines, so the repeat that resumes the order goes through on
        the last unit, and a changed checkout of the same lines is still
        held as far as the stock allows.

        The first statement locks the ``Cart`` row (``select_for_update``),
        the lock checkout takes first, so the order is cart, then products,
        the same as checkout. This call, a checkout of the cart and the
        login merge that rehomes its holds therefore run one at a time: the
        holds read below cannot change under it, and a checkout never reads
        a hold set this call is half way through replacing. Cart rows are
        locked here, in checkout, in the merge, on reorder, on coupon apply
        and during online payment settlement.

        Order creation consumes the session's unconsumed holds
        (``CheckoutService._consume_stock_for_order``), so after this call
        those are exactly the ones returned.

        Args:
            cart: The cart whose holds are replaced (its UUID is the
                session id of the holds, its user their owner)
            quantities: product id -> units wanted, every one positive

        Returns:
            The new reservations, in ascending product id order.

        Raises:
            Cart.DoesNotExist: The cart was deleted meanwhile
            ValueError: A quantity is not positive
            ProductNotFoundError: A product does not exist
            CartStockUnavailableError: One or more lines are short. Every
                short line is reported and the transaction is rolled back,
                so the cart keeps the holds it had.
        """
        if any(quantity <= 0 for quantity in quantities.values()):
            raise ValueError("Quantity must be positive")

        from cart.models import Cart
        from order.checkout.resume import lines_of_an_unpaid_order

        locked_cart = Cart.objects.select_for_update().get(pk=cart.pk)
        session_id = str(locked_cart.uuid)
        user_id = locked_cart.user_id

        held_products = StockReservation.objects.filter(
            session_id=session_id, consumed=False
        ).values_list("product_id", flat=True)
        cls.lock_products({*quantities, *held_products})

        # Read again under the locks: a concurrent request of the same cart
        # either finished before them (its holds are visible) or waits.
        for reservation_id in list(
            StockReservation.objects.filter(
                session_id=session_id, consumed=False
            )
            .order_by("id")
            .values_list("id", flat=True)
        ):
            cls.release_reservation(reservation_id)

        repeat = bool(quantities) and lines_of_an_unpaid_order(
            locked_cart, quantities
        )
        now = timezone.now()
        reservations: list[StockReservation] = []
        shortfalls: list[InsufficientStockError] = []
        for product_id, wanted in sorted(quantities.items()):
            quantity = wanted
            product = (
                Product.objects.filter(pk=product_id).first()
                if repeat
                else None
            )
            if product is not None:
                quantity = min(wanted, cls._free_units(product, now))
                if quantity <= 0:
                    continue
            try:
                reservations.append(
                    cls.reserve_stock(
                        product_id=product_id,
                        quantity=quantity,
                        session_id=session_id,
                        user_id=user_id,
                    )
                )
            except InsufficientStockError as exc:
                shortfalls.append(exc)
        if shortfalls:
            raise CartStockUnavailableError(shortfalls)
        return reservations

    @classmethod
    @transaction.atomic
    def release_reservation(cls, reservation_id: int) -> None:
        """
        Release a stock reservation.

        Marks a reservation as released by setting consumed=True. This is called when:
        - Customer abandons checkout
        - Reservation expires (via cleanup_expired_reservations)
        - Payment fails

        The method validates that the reservation exists and is not already consumed
        before releasing it. It logs the operation to StockLog for audit purposes.

        Note: This method does NOT restore physical stock because reservations don't
        actually decrement stock - they only reserve it. The stock_after in the log
        will equal stock_before since no physical stock change occurs.

        Args:
            reservation_id: ID of the reservation to release

        Raises:
            StockReservationError: If reservation doesn't exist or is already consumed

        Example:
            >>> StockManager.release_reservation(reservation_id=123)
            # Reservation marked as consumed, audit log created
        """
        # PRODUCT FIRST, then the reservation — the same order
        # ``reserve_stock``, ``decrement_stock(respect_reservations=True)``
        # and ``convert_reservation_to_sale`` use.
        #
        # ``of=("self",)`` alone was NOT enough, and the deadlock it was
        # meant to close stayed open. It stops Django locking the product
        # through ``select_related``, but the ``StockLog`` insert further
        # down carries a real FK to ``product``, and PostgreSQL takes
        # ``FOR KEY SHARE`` on the referenced row for every such insert.
        # ``FOR KEY SHARE`` conflicts with ``FOR UPDATE``, so the product
        # lock was taken anyway — just LAST, which is precisely the
        # opposite order and precisely the cycle:
        #
        #   T1 reserve_stock:      FOR UPDATE product, then waits on the
        #                          product's reservation rows
        #   T2 release_reservation: FOR UPDATE reservation, then the log
        #                          insert waits for KEY SHARE on product
        #
        # Reproduced against a real database with two connections;
        # PostgreSQL detected it and aborted one side. On the cart path
        # that abort is not caught, so the per-item loop dies half-done
        # and the reservations it already made are never released — they
        # hold stock for the full TTL, on the contended product.
        #
        # The product id is read without a lock purely to know WHICH row
        # to lock; every check that matters happens after both locks are
        # held, and a reservation is never reassigned to another product.
        try:
            product_id = StockReservation.objects.values_list(
                "product_id", flat=True
            ).get(id=reservation_id)
        except StockReservation.DoesNotExist:
            raise StockReservationError(
                f"Reservation {reservation_id} not found"
            )

        try:
            Product.objects.select_for_update().get(id=product_id)
        except Product.DoesNotExist:
            # `StockReservation.product` is CASCADE, so a product hard-
            # deleted between the unlocked read above and this lock takes
            # the reservation with it. The caller
            # (`CartViewSet.release_reservations`) catches only
            # `StockReservationError`, so letting this through answers
            # 500 for what is really "the reservation is gone".
            raise StockReservationError(
                f"Reservation {reservation_id} not found"
            ) from None

        try:
            reservation = (
                StockReservation.objects.select_for_update(of=("self",))
                .select_related("product")
                .get(id=reservation_id)
            )
        except StockReservation.DoesNotExist:
            raise StockReservationError(
                f"Reservation {reservation_id} not found"
            )

        # Validate reservation is not already consumed
        if reservation.consumed:
            raise StockReservationError(
                f"Reservation {reservation_id} is already consumed"
            )

        # Mark reservation as released (consumed=True indicates it's no longer active)
        # Note: We use consumed=True to mark it as released because the reservation
        # is no longer active. An alternative would be to add a separate 'released'
        # field, but using consumed=True keeps the model simpler.
        reservation.consumed = True
        reservation.save(update_fields=["consumed", "updated_at"])

        # Get current product stock for logging
        product = reservation.product

        # Log the release operation for audit trail
        # Note: stock_before and stock_after are the same because releasing a
        # reservation doesn't change physical stock - it only makes reserved
        # stock available again for other customers
        StockLog.objects.create(
            product=product,
            order=reservation.order,  # Will be None if no order was created
            operation_type=StockLog.OPERATION_RELEASE,
            quantity_delta=reservation.quantity,  # Positive because stock is being freed
            stock_before=product.stock,
            stock_after=product.stock,  # Physical stock unchanged
            reason=f"Reservation {reservation_id} released for session {reservation.session_id}",
            performed_by=reservation.reserved_by,
        )

    @classmethod
    @transaction.atomic
    def convert_reservation_to_sale(
        cls, reservation_id: int, order_id: int
    ) -> None:
        """
        Convert reservation to actual stock decrement.

        This method is called when payment succeeds and converts a temporary
        stock reservation into a permanent stock decrement. It atomically:
        1. Locks the product row to prevent race conditions
        2. Decrements the product's physical stock
        3. Marks the reservation as consumed
        4. Links the reservation to the order
        5. Logs the operation to StockLog for audit trail

        The operation is atomic - if any step fails, all changes are rolled back.
        This ensures data consistency and prevents stock discrepancies.

        Args:
            reservation_id: ID of the reservation to convert
            order_id: ID of the order that consumed this reservation

        Raises:
            StockReservationError: If reservation doesn't exist, is already consumed,
                                  or is expired
            InsufficientStockError: If product stock is insufficient (shouldn't happen
                                   if reservation was valid, but checked for safety)

        Example:
            >>> # After payment succeeds
            >>> StockManager.convert_reservation_to_sale(
            ...     reservation_id=123,
            ...     order_id=456
            ... )
            # Reservation marked as consumed, stock decremented, audit log created
        """
        # PRODUCT FIRST, then the reservation — the same order
        # ``reserve_stock`` and ``decrement_stock(respect_reservations=True)``
        # use. Taking the reservation first (which the plain
        # select_related also locked the product through, since Django
        # locks related rows too) gave two opposite lock orders for one
        # pair of rows: a checkout converting a reservation and a cart
        # reserving the same hot product could each hold what the other
        # was waiting for, and PostgreSQL aborted one of them.
        #
        # The product id is read without a lock purely to know WHICH
        # product row to lock; every check that matters happens after
        # both locks are held.
        try:
            product_id = StockReservation.objects.values_list(
                "product_id", flat=True
            ).get(id=reservation_id)
        except StockReservation.DoesNotExist:
            raise StockReservationError(
                f"Reservation {reservation_id} not found"
            )

        product = Product.objects.select_for_update().get(id=product_id)

        try:
            reservation = StockReservation.objects.select_for_update(
                of=("self",)
            ).get(id=reservation_id)
        except StockReservation.DoesNotExist:
            raise StockReservationError(
                f"Reservation {reservation_id} not found"
            )

        # Validate reservation is not already consumed
        if reservation.consumed:
            raise StockReservationError(
                f"Reservation {reservation_id} is already consumed"
            )

        # Validate reservation has not expired
        # While expired reservations should be cleaned up, we check here for safety
        if reservation.is_expired:
            raise StockReservationError(
                f"Reservation {reservation_id} has expired at {reservation.expires_at}"
            )

        # Validate sufficient stock
        # This should always pass if the reservation was valid, but we check
        # for safety in case stock was manually adjusted
        if product.stock < reservation.quantity:
            raise InsufficientStockError(
                product_id=product.id,
                available=product.stock,
                requested=reservation.quantity,
            )

        # Store stock before decrement for audit log
        stock_before = product.stock

        # Atomically decrement the product's physical stock
        product.stock -= reservation.quantity

        # Set change reason to identify this as a StockManager operation
        # This prevents the signal handler from creating duplicate logs
        product._change_reason = "StockManager: convert_reservation_to_sale"
        product.save(update_fields=["stock", "updated_at"])

        # Mark reservation as consumed and link to order
        reservation.consumed = True
        reservation.order_id = order_id
        reservation.save(update_fields=["consumed", "order_id", "updated_at"])

        # Log the operation to StockLog for audit trail
        # This creates a permanent record of the stock decrement
        StockLog.objects.create(
            product=product,
            order_id=order_id,
            operation_type=StockLog.OPERATION_DECREMENT,
            quantity_delta=-reservation.quantity,  # Negative because stock decreased
            stock_before=stock_before,
            stock_after=product.stock,
            reason=f"Reservation {reservation_id} converted to sale for order {order_id}",
            performed_by=reservation.reserved_by,
        )

    @classmethod
    @transaction.atomic
    def decrement_stock(
        cls,
        product_id: int,
        quantity: int,
        order_id: int,
        reason: str = "order_created",
        *,
        respect_reservations: bool = False,
    ) -> None:
        """
        Directly decrement stock (for admin operations or direct orders).

        This method is used for direct stock decrements that don't go through
        the reservation system. It's typically used for:
        - Admin-initiated stock adjustments
        - Direct orders that bypass the reservation flow
        - Manual inventory corrections

        The method atomically:
        1. Locks the product row using SELECT FOR UPDATE to prevent race conditions
        2. Validates that sufficient stock is available
        3. Decrements the product's physical stock
        4. Logs the operation to StockLog for audit trail

        Unlike convert_reservation_to_sale, this method doesn't check for or
        consume any reservations - it directly modifies the stock level.

        Args:
            product_id: ID of the product to decrement
            quantity: Number of units to decrement
            order_id: ID of the order associated with this decrement
            reason: Human-readable reason for the decrement (default: "order_created")

        Raises:
            ProductNotFoundError: If product doesn't exist
            InsufficientStockError: If not enough stock available
            ValueError: If quantity is not positive

        Example:
            >>> # Admin manually adjusts stock for an order
            >>> StockManager.decrement_stock(
            ...     product_id=123,
            ...     quantity=5,
            ...     order_id=456,
            ...     reason="Manual order adjustment by admin"
            ... )
            # Stock decremented, audit log created
        """
        # Validate quantity
        if quantity <= 0:
            raise ValueError("Quantity must be positive")

        # Lock the product row using SELECT FOR UPDATE to prevent race conditions
        # This ensures no other transaction can modify the product's stock
        # until this transaction completes
        try:
            product = Product.objects.select_for_update().get(id=product_id)
        except Product.DoesNotExist:
            raise ProductNotFoundError(product_id=product_id)

        # Validate sufficient stock. Admin / direct paths check raw physical
        # stock; the no-reservation checkout fallback opts in to also subtract
        # OTHER sessions' active reservations so it can't oversell inventory
        # another shopper has already reserved (G0284).
        available = product.stock
        if respect_reservations:
            now = timezone.now()
            active_reservations = (
                StockReservation.objects.select_for_update().filter(
                    product=product, consumed=False, expires_at__gt=now
                )
            )
            available = product.stock - sum(
                r.quantity for r in active_reservations
            )

        if available < quantity:
            raise InsufficientStockError(
                product_id=product_id,
                available=available,
                requested=quantity,
            )

        # Store stock before decrement for audit log
        stock_before = product.stock

        # Atomically decrement the product's physical stock
        # We use direct assignment rather than F() expression here because
        # we've already locked the row with select_for_update
        product.stock -= quantity

        # Set change reason to identify this as a StockManager operation
        # This prevents the signal handler from creating duplicate logs
        product._change_reason = "StockManager: decrement_stock"
        product.save(update_fields=["stock", "updated_at"])

        # Log the operation to StockLog for audit trail
        # This creates a permanent record of the stock decrement with
        # before/after values for complete auditability
        StockLog.objects.create(
            product=product,
            order_id=order_id,
            operation_type=StockLog.OPERATION_DECREMENT,
            quantity_delta=-quantity,  # Negative because stock decreased
            stock_before=stock_before,
            stock_after=product.stock,
            reason=reason,
            performed_by=None,  # No user context for direct decrements
        )

    @classmethod
    @transaction.atomic
    def increment_stock(
        cls,
        product_id: int,
        quantity: int,
        order_id: int,
        reason: str = "order_cancelled",
        performed_by=None,
        order_item_id: int | None = None,
    ) -> None:
        """
        Increment stock (for cancellations/returns).

        This method is used to restore stock when orders are cancelled or items
        are returned. It's typically used for:
        - Order cancellations (restoring stock to available inventory)
        - Product returns (adding returned items back to stock)
        - Manual inventory corrections (admin adjustments)

        The method atomically:
        1. Locks the product row using SELECT FOR UPDATE to prevent race conditions
        2. Increments the product's physical stock
        3. Logs the operation to StockLog for audit trail

        Unlike decrement_stock, this method does not validate stock levels since
        we're adding stock back. However, it still uses atomic transactions and
        proper locking to ensure data consistency.

        Args:
            product_id: ID of the product to increment
            quantity: Number of units to add back to stock
            order_id: ID of the order associated with this increment
            reason: Human-readable reason for the increment (default: "order_cancelled")
            performed_by: UserAccount who did it, when a person did (staff
                restocking a return); None for system operations.
            order_item_id: The order line whose returned units these are,
                for a return restocked line by line; the profit report
                gives that line's cost back by it.

        Raises:
            ProductNotFoundError: If product doesn't exist
            ValueError: If quantity is not positive

        Example:
            >>> # Order is cancelled, restore stock
            >>> StockManager.increment_stock(
            ...     product_id=123,
            ...     quantity=5,
            ...     order_id=456,
            ...     reason="Order cancelled by customer"
            ... )
            # Stock incremented, audit log created
        """
        # Validate quantity
        if quantity <= 0:
            raise ValueError("Quantity must be positive")

        # Lock the product row using SELECT FOR UPDATE to prevent race conditions
        # This ensures no other transaction can modify the product's stock
        # until this transaction completes
        try:
            product = Product.objects.select_for_update().get(id=product_id)
        except Product.DoesNotExist:
            raise ProductNotFoundError(product_id=product_id)

        # Store stock before increment for audit log
        stock_before = product.stock

        # Atomically increment the product's physical stock
        # We use direct assignment rather than F() expression here because
        # we've already locked the row with select_for_update
        product.stock += quantity

        # Set change reason to identify this as a StockManager operation
        # This prevents the signal handler from creating duplicate logs
        product._change_reason = "StockManager: increment_stock"
        product.save(update_fields=["stock", "updated_at"])

        # Log the operation to StockLog for audit trail
        # This creates a permanent record of the stock increment with
        # before/after values for complete auditability
        StockLog.objects.create(
            product=product,
            order_id=order_id,
            order_item_id=order_item_id,
            operation_type=StockLog.OPERATION_INCREMENT,
            quantity_delta=quantity,  # Positive because stock increased
            stock_before=stock_before,
            stock_after=product.stock,
            reason=reason,
            performed_by_staff_id=staff_id(performed_by),
        )

    @classmethod
    @transaction.atomic
    def adjust_stock(
        cls,
        product,
        delta: int,
        reason: str = "admin order item edit",
        performed_by=None,
        order_id: int | None = None,
    ) -> None:
        """
        Adjust a product's stock by a signed delta with a full audit log.

        Positive delta → INCREMENT (stock increases).
        Negative delta → DECREMENT (stock decreases, floored at 0).
        Zero delta is a no-op.

        Uses SELECT FOR UPDATE on the product row so concurrent adjustments
        are serialised. Writes a StockLog row for every non-zero change.

        Args:
            product:      Product instance (must already exist in the DB).
            delta:        Signed integer change. Positive = restock, negative =
                          consume.
            reason:       Human-readable reason written to StockLog.
            performed_by: Optional UserAccount instance (None for system ops).
            order_id:     Order this movement belongs to, when there is one.
                          ``cancel_order`` restores stock by summing the
                          physical movements logged AGAINST THE ORDER, so an
                          unattributed adjustment is stock the order can never
                          give back.
        """
        if delta == 0:
            return

        # Lock the product row before reading/writing stock.
        locked = type(product).objects.select_for_update().get(pk=product.pk)
        stock_before = locked.stock

        if delta > 0:
            locked.stock += delta
            operation_type = StockLog.OPERATION_INCREMENT
        else:
            # Floor at 0 — mirror the Greatest(F("stock") + delta, 0) guard.
            locked.stock = max(0, locked.stock + delta)
            operation_type = StockLog.OPERATION_DECREMENT

        locked._change_reason = "StockManager: adjust_stock"
        locked.save(update_fields=["stock", "updated_at"])

        # Log what MOVED, not what was asked for. The floor above can
        # make those differ (2 on the shelf, delta -5, stock lands on 0
        # having moved 2), and the log is read back as fact:
        # ``cancel_order`` restores an order by summing its
        # ``quantity_delta`` rows, so recording -5 there would put three
        # units on the shelf that never left it. Keeping
        # ``stock_before + quantity_delta == stock_after`` true is the
        # whole point of an audit row.
        applied = locked.stock - stock_before
        StockLog.objects.create(
            product=locked,
            order_id=order_id,
            operation_type=operation_type,
            quantity_delta=applied,
            stock_before=stock_before,
            stock_after=locked.stock,
            reason=(
                reason
                if applied == delta
                else f"{reason} (requested {delta}, floored at 0)"
            ),
            performed_by_staff_id=staff_id(performed_by),
        )

    @classmethod
    @transaction.atomic
    def set_stock(
        cls,
        product_id: int,
        quantity: int,
        *,
        reason_code: StockLogReason,
        reason: str = "",
        performed_by=None,
    ) -> bool:
        """
        Set a product's stock to an absolute ``quantity`` with one log row.

        For a writer that knows the number it wants rather than a delta
        (the catalogue import). The row is locked first, the new stock is
        saved under a ``StockManager`` change reason so the stock-save
        signal does not write its own ``MANUAL_ADJUSTMENT`` row, and
        exactly one ``StockLog`` row records the move. A stock that
        already equals ``quantity`` writes nothing: no save, no history,
        no log, no reindex.

        Returns whether the stock changed.

        Raises:
            ProductNotFoundError: If the product doesn't exist
            ValueError: If ``quantity`` is negative
        """
        if quantity < 0:
            raise ValueError("Quantity must not be negative")

        try:
            product = Product.objects.select_for_update().get(pk=product_id)
        except Product.DoesNotExist:
            raise ProductNotFoundError(product_id=product_id)

        stock_before = product.stock
        if stock_before == quantity:
            return False

        product.stock = quantity
        product._change_reason = "StockManager: set_stock"
        product.save(update_fields=["stock", "updated_at"])

        delta = quantity - stock_before
        StockLog.objects.create(
            product=product,
            operation_type=(
                StockLog.OPERATION_INCREMENT
                if delta > 0
                else StockLog.OPERATION_DECREMENT
            ),
            quantity_delta=delta,
            stock_before=stock_before,
            stock_after=quantity,
            reason_code=reason_code,
            reason=reason,
            performed_by_staff_id=staff_id(performed_by),
        )
        return True

    @classmethod
    def get_available_stock(
        cls,
        product_id: int,
        exclude_session_id: str | None = None,
    ) -> int:
        """
        Calculate available stock for a product.

        This method calculates the available stock by subtracting active
        reservations from the total physical stock. Available stock represents
        the quantity that can be reserved or purchased by new customers.

        The calculation is:
            available_stock = total_stock - sum(active_reservations.quantity)

        Where active reservations are those that are:
        - Not consumed (consumed=False) - reservation hasn't been converted to sale
        - Not expired (expires_at > now) - reservation is still within TTL
          (configurable via STOCK_RESERVATION_TTL_MINUTES setting)

        This method does NOT use SELECT FOR UPDATE because it's a read-only
        operation and doesn't modify any data. It provides a point-in-time
        snapshot of available stock.

        Note: The returned value may become stale immediately in high-concurrency
        scenarios. For atomic operations that require stock validation, use
        reserve_stock() or decrement_stock() which use proper locking.

        Args:
            product_id: ID of the product to check
            exclude_session_id: Optional session ID whose reservations should
                be excluded from the calculation. Used during order creation
                to avoid counting the cart's own reservations against itself.

        Returns:
            int: Number of units available for reservation or purchase

        Raises:
            ProductNotFoundError: If product doesn't exist
        """
        # Fetch the product to get total stock
        # We don't use select_for_update here because this is a read-only operation
        try:
            product = Product.objects.get(id=product_id)
        except Product.DoesNotExist:
            raise ProductNotFoundError(product_id=product_id)

        # Get current time for expiration check
        now = timezone.now()

        # Calculate sum of active reservation quantities
        # Active reservations are those that are:
        # 1. Not consumed (consumed=False) - not yet converted to actual sale
        # 2. Not expired (expires_at > now) - still within the store's
        #    STOCK_RESERVATION_TTL_MINUTES
        active_reservations = StockReservation.objects.filter(
            product=product, consumed=False, expires_at__gt=now
        )

        # Exclude reservations belonging to a specific session (e.g. the
        # cart that already reserved this stock during checkout)
        if exclude_session_id:
            active_reservations = active_reservations.exclude(
                session_id=exclude_session_id
            )

        # Sum up all active reservation quantities
        # If no active reservations exist, sum returns 0
        reserved_quantity = sum(
            reservation.quantity for reservation in active_reservations
        )

        # Calculate and return available stock
        # This is the quantity that can be reserved or purchased by new customers
        # Ensure we don't return negative values (can happen if reservations exceed stock)
        available_stock = max(0, product.stock - reserved_quantity)

        return available_stock

    @classmethod
    def cleanup_expired_reservations(cls) -> int:
        """
        Remove expired reservations and restore available stock.

        This method is designed to be called by a Celery periodic task every
        5 minutes to clean up reservations that have exceeded their TTL
        (Time To Live, the store's STOCK_RESERVATION_TTL_MINUTES setting).

        The method finds all reservations where:
        - expires_at < current_time (reservation has expired)
        - consumed = False (reservation hasn't been converted to a sale)

        For each expired reservation, it:
        1. Marks the reservation as released (consumed=True)
        2. Logs the operation to StockLog for audit trail

        Note: This method does NOT restore physical stock because reservations
        don't actually decrement stock - they only reserve it. The stock_after
        in the log will equal stock_before since no physical stock change occurs.

        Each BATCH is its own transaction; the method as a whole is not
        one. It carried a ``@transaction.atomic`` decorator, which made
        that false: Django opens a transaction at the OUTERMOST atomic
        block and inner blocks only create savepoints
        (``Atomic.__exit__`` releases a savepoint when
        ``connection.in_atomic_block``, and calls ``connection.commit()``
        only when it is not). So no batch committed on its own, every
        row lock was held until the method returned, and a failure in
        the last batch rolled back all the earlier ones — which is
        precisely the behaviour the batching below exists to avoid.

        Returns:
            int: Count of expired reservations that were cleaned up

        Example:
            >>> # Called by Celery periodic task every 5 minutes
            >>> count = StockManager.cleanup_expired_reservations()
            >>> print(f"Cleaned up {count} expired reservations")
            Cleaned up 15 expired reservations

            >>> # Typical Celery task implementation:
            >>> @app.task
            >>> def cleanup_expired_stock_reservations():
            ...     count = StockManager.cleanup_expired_reservations()
            ...     logger.info(f"Cleaned up {count} expired reservations")
            ...     return count
        """
        now = timezone.now()
        total = 0

        # BOUNDED batches, each its own transaction. This used to load
        # every expired reservation in one go, put every id into a single
        # `id__in=[...]`, then build every StockLog in Python with that
        # transaction still open. After any outage the backlog is however
        # many reservations expired meanwhile, and the connection carries
        # `statement_timeout=30000` and
        # `idle_in_transaction_session_timeout=10000` — so a large enough
        # backlog either times out on the UPDATE or gets its backend
        # terminated while the list comprehension runs. Either way it
        # rolls back, `consumed` stays False, the next run faces the same
        # (larger) batch, and the caller logs a clean success because it
        # swallows the exception. The backlog never drains.
        while True:
            with transaction.atomic():
                batch = list(
                    StockReservation.objects.filter(
                        expires_at__lt=now, consumed=False
                    )
                    .select_related("product", "reserved_by")
                    .order_by("product_id", "id")[: cls.CLEANUP_BATCH_SIZE]
                )
                if not batch:
                    break

                # Lock the products FIRST, in id order — the same order
                # every other path here uses. The `bulk_create` below
                # carries a real FK to `product`, and PostgreSQL takes
                # `FOR KEY SHARE` on each referenced row for it; without
                # this that lock lands AFTER the reservation rows are
                # already locked, which is the opposite order to
                # `reserve_stock` and deadlocks on a contended product.
                cls.lock_products(r.product_id for r in batch)

                # Re-read the batch under the product locks, keeping
                # only what is still unconsumed, and lock those rows too.
                # A reservation converted to a sale between the unlocked
                # SELECT above and here must be released by nobody — and
                # must not appear in the audit log or the returned count
                # either, which is what reusing the stale `batch` did.
                # products-then-reservations is the same lock order
                # `reserve_stock` uses, so adding the second lock cannot
                # deadlock against it.
                releasable = list(
                    StockReservation.objects.select_for_update()
                    .select_related("product")
                    .filter(id__in=[r.id for r in batch], consumed=False)
                    .order_by("id")
                )
                if not releasable:
                    continue

                StockReservation.objects.filter(
                    id__in=[r.id for r in releasable]
                ).update(consumed=True, updated_at=now)

                # Releasing a reservation does not change physical stock,
                # so stock_before and stock_after are identical.
                StockLog.objects.bulk_create(
                    [
                        StockLog(
                            product=reservation.product,
                            order=reservation.order,
                            operation_type=StockLog.OPERATION_RELEASE,
                            quantity_delta=reservation.quantity,
                            stock_before=reservation.product.stock,
                            stock_after=reservation.product.stock,
                            reason=(
                                f"Expired reservation {reservation.id} "
                                f"auto-released (expired at "
                                f"{reservation.expires_at})"
                            ),
                            performed_by=reservation.reserved_by,
                        )
                        for reservation in releasable
                    ]
                )
                total += len(releasable)

        return total
