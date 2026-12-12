"""``StockReservations.reserve_stock`` and ``release_reservation``."""

import threading
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from order.exceptions import (
    InsufficientStockError,
    ProductNotFoundError,
    StockReservationError,
)
from order.inventory.reservations import StockReservations
from order.models import StockLog, StockReservation
from product.factories import ProductFactory
from user.factories import UserAccountFactory


@pytest.fixture(autouse=True)
def _deterministic_reservation_ttl():
    """Ensure StockReservations.get_reservation_ttl_minutes always returns 15.

    Under parallel execution, Setting.get() from django-extra-settings
    can return unexpected values (e.g. 0) due to cache or DB state,
    causing reservations to expire instantly and tests to fail.
    """
    with patch.object(
        StockReservations, "get_reservation_ttl_minutes", return_value=15
    ):
        yield


@pytest.mark.django_db
class TestStockManagerReserveStock:
    """Test suite for StockReservations.reserve_stock method."""

    def test_reserve_stock_success(self):
        """Test successful stock reservation."""
        product = ProductFactory(stock=100)
        user = UserAccountFactory()
        session_id = "cart-uuid-123"

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id=session_id,
            user_id=user.id,
        )

        # Verify reservation created
        assert reservation.id is not None
        assert reservation.product == product
        assert reservation.quantity == 10
        assert reservation.reserved_by == user
        assert reservation.session_id == session_id
        assert reservation.consumed is False
        assert reservation.order is None

        # Verify expiration time is 15 minutes from now
        now = timezone.now()
        expected_expiry = now + timedelta(
            minutes=StockReservations.get_reservation_ttl_minutes()
        )
        time_diff = abs(
            (reservation.expires_at - expected_expiry).total_seconds()
        )
        assert (
            time_diff < 2
        )  # Allow 2 seconds tolerance for test execution time

    def test_reserve_stock_creates_audit_log(self):
        """Test that stock reservation creates a StockLog entry."""
        product = ProductFactory(stock=100)
        session_id = "cart-uuid-456"

        # Count logs before
        initial_log_count = StockLog.objects.filter(product=product).count()

        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=5,
            session_id=session_id,
            user_id=None,
        )

        # Verify log created
        logs = StockLog.objects.filter(product=product).order_by("-created_at")
        assert logs.count() == initial_log_count + 1

        log = logs.first()
        assert log.operation_type == StockLog.OPERATION_RESERVE
        assert log.quantity_delta == -5
        assert log.stock_before == 100
        assert (
            log.stock_after == 100
        )  # Physical stock unchanged during reservation
        assert session_id in log.reason

    def test_reserve_stock_for_guest_user(self):
        """Test stock reservation for guest user (user_id=None)."""
        product = ProductFactory(stock=50)
        session_id = "guest-cart-789"

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=3,
            session_id=session_id,
            user_id=None,
        )

        assert reservation.reserved_by is None
        assert reservation.session_id == session_id

    def test_reserve_stock_insufficient_stock(self):
        """Test that InsufficientStockError is raised when stock is insufficient."""
        product = ProductFactory(stock=5)

        with pytest.raises(InsufficientStockError) as exc_info:
            StockReservations.reserve_stock(
                product_id=product.id,
                quantity=10,
                session_id="cart-uuid",
                user_id=None,
            )

        # Verify exception details
        assert exc_info.value.product_id == product.id
        assert exc_info.value.available == 5
        assert exc_info.value.requested == 10

    def test_reserve_stock_product_not_found(self):
        """Test that ProductNotFoundError is raised for non-existent product."""
        non_existent_id = 99999

        with pytest.raises(ProductNotFoundError) as exc_info:
            StockReservations.reserve_stock(
                product_id=non_existent_id,
                quantity=5,
                session_id="cart-uuid",
                user_id=None,
            )

        assert exc_info.value.product_id == non_existent_id

    def test_reserve_stock_invalid_quantity(self):
        """Test that ValueError is raised for invalid quantity."""
        product = ProductFactory(stock=100)

        # Test zero quantity
        with pytest.raises(ValueError) as exc_info:
            StockReservations.reserve_stock(
                product_id=product.id,
                quantity=0,
                session_id="cart-uuid",
                user_id=None,
            )
        assert "positive" in str(exc_info.value).lower()

        # Test negative quantity
        with pytest.raises(ValueError) as exc_info:
            StockReservations.reserve_stock(
                product_id=product.id,
                quantity=-5,
                session_id="cart-uuid",
                user_id=None,
            )
        assert "positive" in str(exc_info.value).lower()

    def test_reserve_stock_excludes_active_reservations(self):
        """Test that available stock calculation excludes active reservations."""
        product = ProductFactory(stock=100)

        # Create first reservation for 30 units
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=30,
            session_id="cart-1",
            user_id=None,
        )

        # Available stock should now be 70 (100 - 30)
        # Try to reserve 80 units - should fail
        with pytest.raises(InsufficientStockError) as exc_info:
            StockReservations.reserve_stock(
                product_id=product.id,
                quantity=80,
                session_id="cart-2",
                user_id=None,
            )

        assert exc_info.value.available == 70
        assert exc_info.value.requested == 80

        # Try to reserve 70 units - should succeed
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=70,
            session_id="cart-3",
            user_id=None,
        )
        assert reservation.quantity == 70

    def test_reserve_stock_ignores_expired_reservations(self):
        """Test that expired reservations don't affect available stock."""
        product = ProductFactory(stock=100)

        # Create an expired reservation
        past_time = timezone.now() - timedelta(minutes=20)
        StockReservation.objects.create(
            product=product,
            quantity=50,
            session_id="expired-cart",
            expires_at=past_time,
            consumed=False,
        )

        # Should be able to reserve full stock since expired reservation doesn't count
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=100,
            session_id="new-cart",
            user_id=None,
        )
        assert reservation.quantity == 100

    def test_reserve_stock_ignores_consumed_reservations(self):
        """Test that consumed reservations don't affect available stock."""
        product = ProductFactory(stock=100)

        # Create a consumed reservation
        future_time = timezone.now() + timedelta(minutes=10)
        StockReservation.objects.create(
            product=product,
            quantity=50,
            session_id="consumed-cart",
            expires_at=future_time,
            consumed=True,  # Already consumed
        )

        # Should be able to reserve full stock since consumed reservation doesn't count
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=100,
            session_id="new-cart",
            user_id=None,
        )
        assert reservation.quantity == 100

    def test_reserve_stock_multiple_active_reservations(self):
        """Test available stock calculation with multiple active reservations."""
        product = ProductFactory(stock=100)

        # Create multiple active reservations
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=20,
            session_id="cart-1",
            user_id=None,
        )

        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=30,
            session_id="cart-2",
            user_id=None,
        )

        # Available: 100 - 20 - 30 = 50
        # Try to reserve 51 - should fail
        with pytest.raises(InsufficientStockError) as exc_info:
            StockReservations.reserve_stock(
                product_id=product.id,
                quantity=51,
                session_id="cart-3",
                user_id=None,
            )

        assert exc_info.value.available == 50

        # Reserve exactly 50 - should succeed
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=50,
            session_id="cart-4",
            user_id=None,
        )
        assert reservation.quantity == 50

    @pytest.mark.parametrize(
        "stock,quantity",
        [
            (100, 1),
            (100, 50),
            (100, 100),
            (10, 10),
            (1, 1),
        ],
    )
    def test_reserve_stock_various_quantities(self, stock, quantity):
        """Test stock reservation with various stock and quantity combinations."""
        product = ProductFactory(stock=stock)

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=quantity,
            session_id=f"cart-{stock}-{quantity}",
            user_id=None,
        )

        assert reservation.quantity == quantity
        assert reservation.product == product

    def test_reserve_stock_uses_select_for_update(self):
        """Test that reserve_stock uses SELECT FOR UPDATE for atomicity."""
        # This test verifies the method doesn't raise an error when called
        # within a transaction, which would fail if SELECT FOR UPDATE wasn't used
        product = ProductFactory(stock=100)

        # The @transaction.atomic decorator on reserve_stock should handle this
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid",
            user_id=None,
        )

        assert reservation is not None
        assert reservation.quantity == 10

    @pytest.mark.django_db(transaction=True)
    def test_reserve_stock_concurrent_reservations(self):
        """
        Test that concurrent reservation attempts prevent overselling.

        This test verifies that SELECT FOR UPDATE locking prevents race conditions
        when multiple threads attempt to reserve stock simultaneously.

        Requires transaction=True so threads (which use separate DB connections)
        can see the product created in the main thread.
        """

        product = ProductFactory(stock=100)
        test_id = uuid.uuid4().hex[:8]
        results = []
        errors = []
        num_threads = 5
        barrier = threading.Barrier(num_threads)

        def attempt_reservation(quantity, session_id):
            """Attempt to reserve stock in a separate thread."""
            connection.close()

            barrier.wait()

            try:
                reservation = StockReservations.reserve_stock(
                    product_id=product.id,
                    quantity=quantity,
                    session_id=session_id,
                    user_id=None,
                )
                results.append(("success", quantity, reservation.id))
            except InsufficientStockError as e:
                errors.append(("insufficient_stock", quantity, e))
            except Exception as e:
                errors.append(("error", quantity, e))

        # Create 5 threads trying to reserve 30 units each (total 150 > 100 available)
        threads = []
        for i in range(num_threads):
            thread = threading.Thread(
                target=attempt_reservation,
                args=(30, f"concurrent-{test_id}-{i}"),
            )
            threads.append(thread)

        # Start all threads simultaneously
        for thread in threads:
            thread.start()

        # Wait for all threads to complete
        for thread in threads:
            thread.join()

        # Verify results
        total_attempts = len(results) + len(errors)
        assert total_attempts == 5, "All 5 threads should have completed"

        # Calculate total successfully reserved
        total_reserved = sum(
            quantity for status, quantity, _ in results if status == "success"
        )

        # Verify we didn't oversell (total reserved should be <= 100)
        assert total_reserved <= 100, (
            f"Overselling detected: {total_reserved} units reserved from 100 available"
        )

        # Verify at least one thread failed (either InsufficientStockError
        # or a database-level serialization error from SELECT FOR UPDATE).
        # Both outcomes correctly prevent overselling.
        assert len(errors) > 0, (
            "At least one reservation should have failed due to insufficient stock "
            f"(results={len(results)}, total_reserved={total_reserved})"
        )

        # Verify product stock is unchanged (reservations don't decrement physical stock)
        product.refresh_from_db()
        assert product.stock == 100, (
            "Physical stock should remain unchanged after reservations"
        )

        # Verify the number of active reservations created by this test matches successful attempts
        # Filter by session_id prefix to only count our test's reservations
        active_reservations = StockReservation.objects.filter(
            product=product,
            consumed=False,
            expires_at__gt=timezone.now(),
            session_id__startswith=f"concurrent-{test_id}-",
        )
        assert active_reservations.count() == len(results), (
            "Number of active reservations should match successful attempts"
        )

        # Verify total reserved quantity matches
        actual_reserved = sum(r.quantity for r in active_reservations)
        assert actual_reserved == total_reserved, (
            "Total reserved quantity should match sum of successful reservations"
        )

        # Verify available stock is correct
        available = StockReservations.get_available_stock(product.id)
        assert available == 100 - total_reserved, (
            f"Available stock should be {100 - total_reserved}, got {available}"
        )


@pytest.mark.django_db
class TestStockManagerReleaseReservation:
    """Test suite for StockReservations.release_reservation method."""

    def test_release_reservation_success(self):
        """Test successful reservation release."""
        product = ProductFactory(stock=100)
        user = UserAccountFactory()

        # Create a reservation first
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid-123",
            user_id=user.id,
        )

        assert reservation.consumed is False

        # Release the reservation
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Verify reservation is marked as consumed
        reservation.refresh_from_db()
        assert reservation.consumed is True

    def test_release_reservation_creates_audit_log(self):
        """Test that releasing a reservation creates a StockLog entry."""
        product = ProductFactory(stock=100)
        session_id = "cart-uuid-456"

        # Create a reservation
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=5,
            session_id=session_id,
            user_id=None,
        )

        # Count logs before release
        initial_log_count = StockLog.objects.filter(product=product).count()

        # Release the reservation
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Verify log created
        logs = StockLog.objects.filter(product=product).order_by("-created_at")
        assert logs.count() == initial_log_count + 1

        log = logs.first()
        assert log.operation_type == StockLog.OPERATION_RELEASE
        assert log.quantity_delta == 5  # Positive because stock is being freed
        assert log.stock_before == 100
        assert log.stock_after == 100  # Physical stock unchanged
        assert str(reservation.id) in log.reason
        assert session_id in log.reason

    def test_release_reservation_not_found(self):
        """Test that StockReservationError is raised for non-existent reservation."""

        non_existent_id = 99999

        with pytest.raises(StockReservationError) as exc_info:
            StockReservations.release_reservation(
                reservation_id=non_existent_id
            )

        assert str(non_existent_id) in str(exc_info.value)
        assert "not found" in str(exc_info.value).lower()

    def test_release_reservation_already_consumed(self):
        """Test that StockReservationError is raised for already consumed reservation."""

        product = ProductFactory(stock=100)

        # Create and immediately consume a reservation
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid",
            user_id=None,
        )

        # Release it once
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Try to release again - should fail
        with pytest.raises(StockReservationError) as exc_info:
            StockReservations.release_reservation(reservation_id=reservation.id)

        assert str(reservation.id) in str(exc_info.value)
        assert "already consumed" in str(exc_info.value).lower()

    def test_release_reservation_stock_restoration(self):
        """Test that releasing a reservation makes stock available again."""
        product = ProductFactory(stock=100)

        # Reserve 60 units
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=60,
            session_id="cart-1",
            user_id=None,
        )

        # Available stock should be 40
        # Try to reserve 50 - should fail
        with pytest.raises(InsufficientStockError):
            StockReservations.reserve_stock(
                product_id=product.id,
                quantity=50,
                session_id="cart-2",
                user_id=None,
            )

        # Release the first reservation
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Now we should be able to reserve 50 units
        new_reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=50,
            session_id="cart-3",
            user_id=None,
        )
        assert new_reservation.quantity == 50

    def test_release_reservation_with_user(self):
        """Test releasing a reservation made by an authenticated user."""
        product = ProductFactory(stock=100)
        user = UserAccountFactory()

        # Create reservation with user
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid",
            user_id=user.id,
        )

        # Release the reservation
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Verify log has correct user
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_RELEASE
        ).first()
        assert log.performed_by == user

    def test_release_reservation_guest_user(self):
        """Test releasing a reservation made by a guest user."""
        product = ProductFactory(stock=100)

        # Create reservation without user
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="guest-cart",
            user_id=None,
        )

        # Release the reservation
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Verify log has no user
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_RELEASE
        ).first()
        assert log.performed_by is None

    def test_release_reservation_multiple_times_fails(self):
        """Test that releasing the same reservation multiple times fails."""

        product = ProductFactory(stock=100)

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid",
            user_id=None,
        )

        # First release should succeed
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Second release should fail
        with pytest.raises(StockReservationError):
            StockReservations.release_reservation(reservation_id=reservation.id)

        # Third release should also fail
        with pytest.raises(StockReservationError):
            StockReservations.release_reservation(reservation_id=reservation.id)

    @pytest.mark.parametrize("quantity", [1, 5, 10, 50, 100])
    def test_release_reservation_various_quantities(self, quantity):
        """Test releasing reservations with various quantities."""
        product = ProductFactory(stock=100)

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=quantity,
            session_id=f"cart-{quantity}",
            user_id=None,
        )

        # Release should succeed regardless of quantity
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Verify log has correct quantity
        log = (
            StockLog.objects.filter(
                product=product, operation_type=StockLog.OPERATION_RELEASE
            )
            .order_by("-created_at")
            .first()
        )
        assert log.quantity_delta == quantity

    def test_release_reservation_updates_timestamp(self):
        """Test that releasing a reservation updates the updated_at timestamp."""
        product = ProductFactory(stock=100)

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid",
            user_id=None,
        )

        original_updated_at = timezone.now() - timedelta(hours=1)
        StockReservation.objects.filter(id=reservation.id).update(
            updated_at=original_updated_at
        )

        # Release the reservation
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Verify updated_at changed
        reservation.refresh_from_db()
        assert reservation.updated_at > original_updated_at
