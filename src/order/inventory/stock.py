"""Stock the store holds: locking product rows and moving the count (the sale,
the restock, the admin's correction)."""

from collections.abc import Iterable

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from order.enum.stock_log_reason import StockLogReason
from order.exceptions import (
    InsufficientStockError,
    ProductNotFoundError,
)
from order.models import StockLog, StockReservation
from product.models import Product
from tenant.staff_actors import staff_id


class StockManager:
    """
    Manages product stock with atomic operations.

    This class provides methods for:
    - Locking product rows in a fixed order
    - Direct stock decrements/increments (for admin operations)

    Reservations are ``StockReservations``. All operations use
    database-level locking (SELECT FOR UPDATE) to prevent race conditions and
    ensure atomicity.
    """

    @staticmethod
    def units_held_by(order_ids: Iterable[int]) -> dict[int, int]:
        """Product id -> units the orders took out of the stock and have
        not given back, by ascending product id: what canceling them all
        puts back. A product whose units all went back is there with 0.

        Read from the orders' own stock movements, not from the quantities
        they list: a line created outside the checkout took nothing. A
        reservation leaves the physical stock untouched, so only DECREMENT
        and INCREMENT rows count.
        """
        held: dict[int, int] = {}
        for row in (
            StockLog.objects.filter(
                order_id__in=list(order_ids),
                operation_type__in=(
                    StockLog.OPERATION_DECREMENT,
                    StockLog.OPERATION_INCREMENT,
                ),
            )
            .values("order_id", "product_id")
            .annotate(net=Sum("quantity_delta"))
            .order_by("product_id", "order_id")
        ):
            product_id = row["product_id"]
            held[product_id] = held.get(product_id, 0) + max(0, -row["net"])
        return held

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
        order_item_id: int | None = None,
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
            order_item_id: The order line whose units these are, as for
                          :meth:`increment_stock`: the profit report books
                          that line's cost again.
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
            order_item_id=order_item_id,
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
        update_fields = ["stock", "updated_at"]
        if performed_by is not None:
            # The history row is credited to the product's last editor.
            product.changed_by = performed_by
            update_fields.append("changed_by_id")
        product._change_reason = "StockManager: set_stock"
        product.save(update_fields=update_fields)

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
