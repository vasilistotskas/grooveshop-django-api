"""Stock reservations: holding stock for a cart while it checks out, and
handing it back when the hold ends."""

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timedelta

from django.contrib.postgres.expressions import ArraySubquery
from django.db import transaction
from django.db.models import OuterRef
from django.db.models.functions import JSONObject
from django.utils import timezone

from cart.models import Cart
from core import store_settings
from order.exceptions import (
    CartStockUnavailableError,
    InsufficientStockError,
    ProductNotFoundError,
    StockReservationError,
)
from order.inventory.stock import StockManager
from order.models import StockLog, StockReservation
from product.managers.product import active_reserved_quantity_expression
from product.models import Product
lazy from order.payments.unpaid_orders import ReplaceableOrders


def validate_reservation_ttl_minutes_setting(value: object) -> bool:
    """django-extra-settings validator for ``STOCK_RESERVATION_TTL_MINUTES``.

    A reservation that expires on creation (or before it) would hand the
    stock straight back while the shopper is still checking out.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class StockReservations:
    """
    Reserves product stock for a checkout and turns a reservation into a sale.

    This class provides methods for:
    - Reserving stock during checkout (with TTL)
    - Releasing reservations (on abandonment or expiration)
    - Converting reservations to permanent decrements (on payment success)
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
        ttl = store_settings.store_setting("STOCK_RESERVATION_TTL_MINUTES")
        if not validate_reservation_ttl_minutes_setting(ttl):
            raise ValueError(
                "STOCK_RESERVATION_TTL_MINUTES setting is not a positive "
                f"whole number of minutes: {ttl!r}"
            )
        return ttl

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
            >>> reservation = StockReservations.reserve_stock(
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

        The units the cart's own unpaid orders took are the cart's too
        (``ReplaceableOrders.units``): the checkout that follows either
        resumes such an order or replaces it. So a line they cover in part
        is not refused: it holds what is free, up to its quantity, and the
        order's creation takes the rest from the order it replaces. Nobody
        takes what a new order needs before it is created.

        The first statement locks the ``Cart`` row (``select_for_update``),
        the lock checkout takes first, so the order is cart, then products,
        the same as checkout. This call, a checkout of the cart and the
        login merge that rehomes its holds therefore run one at a time: the
        holds read below cannot change under it, and a checkout never reads
        a hold set this call is half way through replacing. Cart rows are
        locked here, in checkout, in the merge, on reorder, on coupon apply
        and during online payment settlement.

        Order creation consumes the session's unconsumed holds
        (``CheckoutStockConsumption._consume_stock_for_order``), so after this call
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

        locked_cart = Cart.objects.select_for_update().get(pk=cart.pk)
        session_id = str(locked_cart.uuid)
        user_id = locked_cart.user_id

        held_products = StockReservation.objects.filter(
            session_id=session_id, consumed=False
        ).values_list("product_id", flat=True)
        StockManager.lock_products({*quantities, *held_products})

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

        coming_back = ReplaceableOrders(locked_cart).units if quantities else {}
        now = timezone.now()
        reservations: list[StockReservation] = []
        shortfalls: list[InsufficientStockError] = []
        for product_id, wanted in sorted(quantities.items()):
            quantity = wanted
            product = (
                Product.objects.filter(pk=product_id).first()
                if coming_back.get(product_id)
                else None
            )
            if product is not None:
                free = cls._free_units(product, now)
                available = free + coming_back[product_id]
                if available < wanted:
                    shortfalls.append(
                        InsufficientStockError(
                            product_id=product_id,
                            available=available,
                            requested=wanted,
                        )
                    )
                    continue
                quantity = min(wanted, free)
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
    def rehome_cart_holds(
        cls, source: Cart, target: Cart, *, omitted: set[int]
    ) -> int:
        """Give *target*, and its owner, the unconsumed holds of *source*,
        a cart merged into it. Release holds for products that did not fit.
        Returns how many moved.

        The caller holds both carts' row locks, so *source* gains no hold
        meanwhile. The products are locked first, then the holds in pk
        order, as everywhere a hold is written: one UPDATE over the holds
        locks them in the order they are stored, which deadlocks with a
        reservation walking the same products the other way.
        """
        held = StockReservation.objects.filter(
            session_id=str(source.uuid), consumed=False
        )
        StockManager.lock_products(held.values_list("product_id", flat=True))
        # Read again under the products' locks: one released or sold while
        # this waited for them stays where it was.
        locked = (
            held.order_by("pk")
            .select_for_update(of=("self",))
            .values_list("pk", "product_id")
        )
        moving = []
        for pk, product_id in locked:
            if product_id in omitted:
                cls.release_reservation(pk)
            else:
                moving.append(pk)
        return StockReservation.objects.filter(pk__in=moving).update(
            session_id=str(target.uuid), reserved_by=target.user_id
        )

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
            >>> StockReservations.release_reservation(reservation_id=123)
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
            >>> StockReservations.convert_reservation_to_sale(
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

    @staticmethod
    def get_available_stocks(
        product_ids: Iterable[int], exclude_session_id: str | None = None
    ) -> dict[int, int]:
        """The units of each product that are free, by product id, in one
        query however many they are: the stock without its active holds
        (neither consumed nor past the store's
        STOCK_RESERVATION_TTL_MINUTES). A product that does not exist, or was
        deleted, is left out.

        *exclude_session_id* leaves a cart's own holds in: they do not count
        against it. Nothing is locked, so the answer can be old at once: a
        write that needs the units takes them through ``reserve_stock`` or
        ``decrement_stock``."""
        return {
            product_id: max(0, stock - held)
            for product_id, stock, held in Product.objects.filter(
                pk__in=product_ids
            )
            .annotate(
                held_quantity=active_reserved_quantity_expression(
                    exclude_session_id=exclude_session_id
                )
            )
            .values_list("pk", "stock", "held_quantity")
        }

    @classmethod
    def units_for_cart(
        cls,
        cart: Cart,
        asked: Collection[tuple[Product, int]],
        *,
        replaceable: ReplaceableOrders,
    ) -> dict[int, int]:
        """:meth:`units_for_carts` of one cart: the units by product id."""
        return cls.units_for_carts({cart: (asked, replaceable)})[cart]

    @staticmethod
    def units_for_carts(
        asked: Mapping[
            Cart, tuple[Collection[tuple[Product, int]], ReplaceableOrders]
        ],
    ) -> dict[Cart, dict[int, int]]:
        """How many units of each product each cart can have, by product id:
        the one rule its checkout judges a line by, and its answer says.

        *asked* holds for each cart the products with the quantity it asks
        for, and its replaceable orders. The free units are the cart's: the
        stock without what other carts hold. Where they do not cover the
        quantity, what the cart's own unpaid orders took is the cart's too:
        the next checkout resumes such an order or replaces it. So the orders
        are read only for a cart that is short, and a line the free units
        cover can be told less than it could have, never less than it asks
        for. Other carts can hold more than there is, after a count or an
        import lowered the stock: that is missing from the orders' units too.

        A product that is not sold gives none, whatever its stock.

        The stock and the holds are read in one statement, however many the
        carts and the products, so they are of one moment.
        """
        sold = {
            product.pk
            for lines, _replaceable in asked.values()
            for product, _quantity in lines
            if product.is_purchasable
        }
        own_holds = (
            StockReservation.objects.active()
            .filter(
                product=OuterRef("pk"),
                session_id__in=[str(cart.uuid) for cart in asked],
            )
            .order_by()
            .values(hold=JSONObject(cart="session_id", units="quantity"))
        )
        # By product, the units free of every hold, and each asked cart's own.
        unheld: dict[int, int] = {}
        own: defaultdict[tuple[int, str], int] = defaultdict(int)
        for pk, stock, held, holds in (
            Product.objects.filter(pk__in=sold)
            .annotate(
                held_quantity=active_reserved_quantity_expression(),
                own_holds=ArraySubquery(own_holds),
            )
            .values_list("pk", "stock", "held_quantity", "own_holds")
        ):
            unheld[pk] = stock - held
            for hold in holds:
                own[pk, hold["cart"]] += hold["units"]
        found: dict[Cart, dict[int, int]] = {}
        for cart, (lines, replaceable) in asked.items():
            units = found[cart] = {}
            for product, quantity in lines:
                available = 0
                if product.pk in unheld:
                    available = unheld[product.pk]
                    available += own[product.pk, str(cart.uuid)]
                    if available < quantity:
                        available += replaceable.units.get(product.pk, 0)
                units[product.pk] = max(0, available)
        return found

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
            >>> count = StockReservations.cleanup_expired_reservations()
            >>> print(f"Cleaned up {count} expired reservations")
            Cleaned up 15 expired reservations

            >>> # Typical Celery task implementation:
            >>> @app.task
            >>> def cleanup_expired_stock_reservations():
            ...     count = StockReservations.cleanup_expired_reservations()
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
                StockManager.lock_products(r.product_id for r in batch)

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
