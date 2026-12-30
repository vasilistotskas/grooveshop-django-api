"""``StockReservations.cleanup_expired_reservations``."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from order.inventory.reservations import StockReservations
from order.models import StockLog, StockReservation
from product.factories import ProductFactory
from tests.utils.store_settings import set_store_setting_int
from user.factories import UserAccountFactory


@pytest.fixture(autouse=True)
def _deterministic_reservation_ttl(db):
    """Hold stock for 15 minutes in every test.

    The store setting row is written, so the real reader and its validation
    run. Under parallel execution a reader left to the declared default or
    to cache or DB state can return another value (e.g. 0), making
    reservations expire instantly and tests fail.
    """
    set_store_setting_int("STOCK_RESERVATION_TTL_MINUTES", 15)


@pytest.mark.django_db
class TestStockManagerCleanupExpiredReservations:
    """Test suite for StockReservations.cleanup_expired_reservations method."""

    def test_cleanup_expired_reservations_success(self):
        """Test successful cleanup of expired reservations."""
        product = ProductFactory(stock=100)

        # Create an expired reservation
        past_time = timezone.now() - timedelta(minutes=20)
        expired_reservation = StockReservation.objects.create(
            product=product,
            quantity=10,
            session_id="expired-cart-1",
            expires_at=past_time,
            consumed=False,
        )

        # Create another expired reservation
        past_time_2 = timezone.now() - timedelta(minutes=30)
        expired_reservation_2 = StockReservation.objects.create(
            product=product,
            quantity=15,
            session_id="expired-cart-2",
            expires_at=past_time_2,
            consumed=False,
        )

        # Create an active (non-expired) reservation
        future_time = timezone.now() + timedelta(minutes=10)
        active_reservation = StockReservation.objects.create(
            product=product,
            quantity=20,
            session_id="active-cart",
            expires_at=future_time,
            consumed=False,
        )

        # Run cleanup
        count = StockReservations.cleanup_expired_reservations()

        assert count == 2

        # Verify expired reservations are marked as consumed
        expired_reservation.refresh_from_db()
        assert expired_reservation.consumed is True

        expired_reservation_2.refresh_from_db()
        assert expired_reservation_2.consumed is True

        # Verify active reservation is NOT marked as consumed
        active_reservation.refresh_from_db()
        assert active_reservation.consumed is False

    def test_cleanup_expired_reservations_creates_audit_logs(self):
        """Test that cleanup creates StockLog entries for each released reservation."""
        product = ProductFactory(stock=100)

        # Create two expired reservations
        past_time = timezone.now() - timedelta(minutes=20)
        expired_1 = StockReservation.objects.create(
            product=product,
            quantity=10,
            session_id="expired-1",
            expires_at=past_time,
            consumed=False,
        )

        expired_2 = StockReservation.objects.create(
            product=product,
            quantity=15,
            session_id="expired-2",
            expires_at=past_time,
            consumed=False,
        )

        # Count logs before cleanup
        initial_log_count = StockLog.objects.filter(product=product).count()

        # Run cleanup
        StockReservations.cleanup_expired_reservations()

        # Verify logs created (2 new logs)
        logs = StockLog.objects.filter(product=product).order_by("-created_at")
        assert logs.count() == initial_log_count + 2

        # Verify log details for first expired reservation
        log_1 = logs.filter(
            operation_type=StockLog.OPERATION_RELEASE, quantity_delta=10
        ).first()
        assert log_1 is not None
        assert log_1.stock_before == 100
        assert log_1.stock_after == 100  # Physical stock unchanged
        assert str(expired_1.id) in log_1.reason
        assert "expired" in log_1.reason.lower()

        # Verify log details for second expired reservation
        log_2 = logs.filter(
            operation_type=StockLog.OPERATION_RELEASE, quantity_delta=15
        ).first()
        assert log_2 is not None
        assert log_2.stock_before == 100
        assert log_2.stock_after == 100  # Physical stock unchanged
        assert str(expired_2.id) in log_2.reason
        assert "expired" in log_2.reason.lower()

    def test_cleanup_expired_reservations_no_expired(self):
        """Test cleanup when there are no expired reservations."""
        product = ProductFactory(stock=100)

        # Create only active reservations
        future_time = timezone.now() + timedelta(minutes=10)
        StockReservation.objects.create(
            product=product,
            quantity=20,
            session_id="active-1",
            expires_at=future_time,
            consumed=False,
        )

        StockReservation.objects.create(
            product=product,
            quantity=30,
            session_id="active-2",
            expires_at=future_time,
            consumed=False,
        )

        assert StockReservations.cleanup_expired_reservations() == 0

        active_count = StockReservation.objects.filter(
            product=product, consumed=False
        ).count()
        assert active_count == 2

    def test_cleanup_expired_reservations_ignores_consumed(self):
        """Test that cleanup ignores already consumed reservations."""
        product = ProductFactory(stock=100)

        # Create an expired but already consumed reservation
        past_time = timezone.now() - timedelta(minutes=20)
        consumed_reservation = StockReservation.objects.create(
            product=product,
            quantity=10,
            session_id="consumed-cart",
            expires_at=past_time,
            consumed=True,  # Already consumed
        )

        assert StockReservations.cleanup_expired_reservations() == 0

        consumed_reservation.refresh_from_db()
        assert consumed_reservation.consumed is True

    def test_cleanup_expired_reservations_restores_available_stock(self):
        """Test that cleanup makes reserved stock available again."""
        product = ProductFactory(stock=100)

        # Create an expired reservation for 60 units
        past_time = timezone.now() - timedelta(minutes=20)
        StockReservation.objects.create(
            product=product,
            quantity=60,
            session_id="expired-cart",
            expires_at=past_time,
            consumed=False,
        )

        # Before cleanup, available stock should be 40 (100 - 60)
        # But since the reservation is expired, get_available_stocks should already exclude it
        available_before = StockReservations.get_available_stocks([product.id])[
            product.id
        ]
        assert available_before == 100  # Expired reservations don't count

        # Run cleanup
        count = StockReservations.cleanup_expired_reservations()
        assert count == 1

        # After cleanup, available stock should still be 100
        available_after = StockReservations.get_available_stocks([product.id])[
            product.id
        ]
        assert available_after == 100

        # Now we should be able to reserve the full stock
        new_reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=100,
            session_id="new-cart",
            user_id=None,
        )
        assert new_reservation.quantity == 100

    def test_cleanup_expired_reservations_multiple_products(self):
        """Test cleanup with expired reservations for multiple products."""
        product_1 = ProductFactory(stock=100)
        product_2 = ProductFactory(stock=200)

        # Create expired reservations for both products
        past_time = timezone.now() - timedelta(minutes=20)

        expired_1 = StockReservation.objects.create(
            product=product_1,
            quantity=10,
            session_id="expired-1",
            expires_at=past_time,
            consumed=False,
        )

        expired_2 = StockReservation.objects.create(
            product=product_2,
            quantity=20,
            session_id="expired-2",
            expires_at=past_time,
            consumed=False,
        )

        # Run cleanup
        count = StockReservations.cleanup_expired_reservations()

        assert count == 2

        expired_1.refresh_from_db()
        assert expired_1.consumed is True

        expired_2.refresh_from_db()
        assert expired_2.consumed is True

    def test_cleanup_expired_reservations_with_user(self):
        """Test cleanup logs correct user for reservations made by authenticated users."""
        product = ProductFactory(stock=100)
        user = UserAccountFactory()

        # Create an expired reservation with user
        past_time = timezone.now() - timedelta(minutes=20)
        StockReservation.objects.create(
            product=product,
            quantity=10,
            session_id="expired-cart",
            expires_at=past_time,
            consumed=False,
            reserved_by=user,
        )

        # Run cleanup
        count = StockReservations.cleanup_expired_reservations()
        assert count == 1

        # Verify log has correct user
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_RELEASE
        ).first()
        assert log is not None
        assert log.performed_by == user

    def test_cleanup_expired_reservations_guest_user(self):
        """Test cleanup logs no user for guest reservations."""
        product = ProductFactory(stock=100)

        # Create an expired reservation without user (guest)
        past_time = timezone.now() - timedelta(minutes=20)
        StockReservation.objects.create(
            product=product,
            quantity=10,
            session_id="guest-expired-cart",
            expires_at=past_time,
            consumed=False,
            reserved_by=None,
        )

        # Run cleanup
        count = StockReservations.cleanup_expired_reservations()
        assert count == 1

        # Verify log has no user
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_RELEASE
        ).first()
        assert log is not None
        assert log.performed_by is None

    def test_cleanup_expired_reservations_empty_database(self):
        """Test cleanup when there are no reservations at all for a specific product."""
        # Create a product with no reservations
        product = ProductFactory(stock=100)

        # Verify no reservations exist for this product
        initial_count = StockReservation.objects.filter(product=product).count()
        assert initial_count == 0

        assert StockReservations.cleanup_expired_reservations() == 0

        # Verify still no reservations for our product (none were created)
        final_count = StockReservation.objects.filter(product=product).count()
        assert final_count == 0

    def test_cleanup_expired_reservations_updates_timestamp(self):
        """Test that cleanup updates the updated_at timestamp of reservations."""
        product = ProductFactory(stock=100)

        # Create an expired reservation
        past_time = timezone.now() - timedelta(minutes=20)
        reservation = StockReservation.objects.create(
            product=product,
            quantity=10,
            session_id="expired-cart",
            expires_at=past_time,
            consumed=False,
        )

        original_updated_at = timezone.now() - timedelta(hours=1)
        StockReservation.objects.filter(id=reservation.id).update(
            updated_at=original_updated_at
        )

        # Run cleanup
        StockReservations.cleanup_expired_reservations()

        # Verify updated_at changed
        reservation.refresh_from_db()
        assert reservation.updated_at > original_updated_at

    @pytest.mark.parametrize(
        "expires_in_minutes,should_cleanup",
        [
            (-45, True),  # Expired 45 minutes ago - should cleanup
            (-15, True),  # Expired 15 minutes ago - should cleanup
            (-5, True),  # Expired 5 minutes ago - should cleanup
            (-1, True),  # Expired 1 minute ago - should cleanup
            (1, False),  # Expires in 1 minute - should NOT cleanup
            (5, False),  # Expires in 5 minutes - should NOT cleanup
            (10, False),  # Expires in 10 minutes - should NOT cleanup
            (60, False),  # Expires in 60 minutes - should NOT cleanup
        ],
    )
    def test_cleanup_expired_reservations_various_expiration_times(
        self, expires_in_minutes, should_cleanup
    ):
        """Test cleanup with various expiration times.

        Uses explicit expires_at values relative to now, independent of
        the TTL configuration, to ensure deterministic behavior.
        """

        product = ProductFactory(stock=100)
        unique_id = uuid.uuid4().hex[:8]

        # Set expires_at directly: negative = past (expired), positive = future (active)
        expires_at = timezone.now() + timedelta(minutes=expires_in_minutes)

        reservation = StockReservation.objects.create(
            product=product,
            quantity=10,
            session_id=f"expiration-test-{unique_id}-{expires_in_minutes}",
            expires_at=expires_at,
            consumed=False,
        )

        # Run cleanup
        count = StockReservations.cleanup_expired_reservations()

        reservation.refresh_from_db()
        assert count == (1 if should_cleanup else 0)
        assert reservation.consumed is should_cleanup

    def test_cleanup_expired_reservations_releases_every_expired(self):
        """Test that cleanup releases every expired reservation."""
        product = ProductFactory(stock=100)

        # Create multiple expired reservations
        past_time = timezone.now() - timedelta(minutes=20)
        reservation_ids = []
        for i in range(5):
            reservation = StockReservation.objects.create(
                product=product,
                quantity=10,
                session_id=f"expired-atomic-{i}",
                expires_at=past_time,
                consumed=False,
            )
            reservation_ids.append(reservation.id)

        # Run cleanup
        count = StockReservations.cleanup_expired_reservations()

        assert count == 5

        # Verify all our reservations are marked as consumed
        consumed_count = StockReservation.objects.filter(
            id__in=reservation_ids, consumed=True
        ).count()
        assert consumed_count == 5
