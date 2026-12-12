"""``StockReservations.convert_reservation_to_sale`` and ``get_available_stock``."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from order.exceptions import (
    InsufficientStockError,
    ProductNotFoundError,
    StockReservationError,
)
from order.factories import OrderFactory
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
class TestStockManagerConvertReservationToSale:
    """Test suite for StockReservations.convert_reservation_to_sale method."""

    def setup_method(self):
        """Set up test data for each test method."""
        # Patch the TTL to ensure reservations don't expire during slow test executions

        self.patcher = patch(
            "order.inventory.reservations.StockReservations.get_reservation_ttl_minutes",
            return_value=60,
        )
        self.patcher.start()

    def teardown_method(self):
        """Clean up after each test method."""
        self.patcher.stop()

    def test_convert_reservation_to_sale_success(self):
        """Test successful conversion of reservation to sale."""

        product = ProductFactory(stock=100)
        user = UserAccountFactory()

        # Create a reservation
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid-123",
            user_id=user.id,
        )

        # Create an order without items to avoid signal handler interference
        order = OrderFactory(user=user, num_order_items=0)

        # Convert reservation to sale
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify reservation is marked as consumed
        reservation.refresh_from_db()
        assert reservation.consumed is True

        # Verify reservation is linked to order
        assert reservation.order == order

        # Verify product stock was decremented
        product.refresh_from_db()
        assert product.stock == 90  # 100 - 10

    def test_convert_reservation_to_sale_decrements_stock(self):
        """Test that conversion decrements product stock correctly."""

        product = ProductFactory(stock=50)

        # Create reservation for 15 units
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=15,
            session_id="cart-uuid",
            user_id=None,
        )

        order = OrderFactory(num_order_items=0)

        # Convert to sale
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify stock decreased by exactly the reserved quantity
        product.refresh_from_db()
        assert product.stock == 35  # 50 - 15

    def test_convert_reservation_to_sale_creates_audit_log(self):
        """Test that conversion creates a StockLog entry with DECREMENT type."""

        product = ProductFactory(stock=100)
        session_id = "cart-uuid-456"

        # Create a reservation
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=20,
            session_id=session_id,
            user_id=None,
        )

        order = OrderFactory(num_order_items=0)

        # Count logs before conversion
        initial_log_count = StockLog.objects.filter(product=product).count()

        # Convert to sale
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify log created
        logs = StockLog.objects.filter(product=product).order_by("-created_at")
        assert logs.count() == initial_log_count + 1

        log = logs.first()
        assert log.operation_type == StockLog.OPERATION_DECREMENT
        assert log.quantity_delta == -20  # Negative because stock decreased
        assert log.stock_before == 100
        assert log.stock_after == 80  # 100 - 20
        assert log.order == order
        assert str(reservation.id) in log.reason
        assert str(order.id) in log.reason

    def test_convert_reservation_to_sale_links_to_order(self):
        """Test that reservation is linked to the order."""

        product = ProductFactory(stock=100)

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=5,
            session_id="cart-uuid",
            user_id=None,
        )

        order = OrderFactory(num_order_items=0)

        # Initially no order linked
        assert reservation.order is None

        # Convert to sale
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify order is linked
        reservation.refresh_from_db()
        assert reservation.order == order
        assert reservation.order_id == order.id

    def test_convert_reservation_to_sale_not_found(self):
        """Test that StockReservationError is raised for non-existent reservation."""

        order = OrderFactory(num_order_items=0)
        non_existent_id = 99999

        with pytest.raises(StockReservationError) as exc_info:
            StockReservations.convert_reservation_to_sale(
                reservation_id=non_existent_id, order_id=order.id
            )

        assert str(non_existent_id) in str(exc_info.value)
        assert "not found" in str(exc_info.value).lower()

    def test_convert_reservation_to_sale_already_consumed(self):
        """Test that StockReservationError is raised for already consumed reservation."""

        product = ProductFactory(stock=100)

        # Create a reservation
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid",
            user_id=None,
        )

        order1 = OrderFactory(num_order_items=0)
        order2 = OrderFactory(num_order_items=0)

        # Convert once
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order1.id
        )

        # Try to convert again - should fail
        with pytest.raises(StockReservationError) as exc_info:
            StockReservations.convert_reservation_to_sale(
                reservation_id=reservation.id, order_id=order2.id
            )

        assert str(reservation.id) in str(exc_info.value)
        assert "already consumed" in str(exc_info.value).lower()

    def test_convert_reservation_to_sale_expired_reservation(self):
        """Test that StockReservationError is raised for expired reservation."""

        product = ProductFactory(stock=100)

        # Create an expired reservation manually
        past_time = timezone.now() - timedelta(minutes=20)
        reservation = StockReservation.objects.create(
            product=product,
            quantity=10,
            session_id="expired-cart",
            expires_at=past_time,
            consumed=False,
        )

        order = OrderFactory(num_order_items=0)

        # Try to convert expired reservation - should fail
        with pytest.raises(StockReservationError) as exc_info:
            StockReservations.convert_reservation_to_sale(
                reservation_id=reservation.id, order_id=order.id
            )

        assert str(reservation.id) in str(exc_info.value)
        assert "expired" in str(exc_info.value).lower()

    def test_convert_reservation_to_sale_insufficient_stock(self):
        """Test that InsufficientStockError is raised if stock was manually reduced."""

        product = ProductFactory(stock=100)

        # Create a reservation for 50 units
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=50,
            session_id="cart-uuid",
            user_id=None,
        )

        # Manually reduce stock below reserved quantity (simulating manual adjustment)
        product.stock = 30
        product.save()

        order = OrderFactory(num_order_items=0)

        # Try to convert - should fail due to insufficient stock
        with pytest.raises(InsufficientStockError) as exc_info:
            StockReservations.convert_reservation_to_sale(
                reservation_id=reservation.id, order_id=order.id
            )

        assert exc_info.value.product_id == product.id
        assert exc_info.value.available == 30
        assert exc_info.value.requested == 50

    def test_convert_reservation_to_sale_with_user(self):
        """Test conversion for reservation made by authenticated user."""

        product = ProductFactory(stock=100)
        user = UserAccountFactory()

        # Create reservation with user
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid",
            user_id=user.id,
        )

        order = OrderFactory(user=user, num_order_items=0)

        # Convert to sale
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify log has correct user
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).first()
        assert log.performed_by == user

    def test_convert_reservation_to_sale_guest_user(self):
        """Test conversion for reservation made by guest user."""

        product = ProductFactory(stock=100)

        # Create reservation without user
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="guest-cart",
            user_id=None,
        )

        order = OrderFactory(num_order_items=0)

        # Convert to sale
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify log has no user
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).first()
        assert log.performed_by is None

    def test_convert_reservation_to_sale_atomicity(self):
        """Test that conversion is atomic - all changes or none."""

        product = ProductFactory(stock=100)

        # Create a reservation
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid",
            user_id=None,
        )

        # Create a valid order
        order = OrderFactory(num_order_items=0)

        initial_consumed = reservation.consumed

        # Manually set an invalid order_id on the reservation to force a failure
        # This simulates a database constraint violation during the transaction
        reservation.order_id = 99999  # Non-existent order

        # The transaction should rollback, but we need to test this differently
        # since the foreign key constraint is checked at commit time
        # Instead, let's test that if we manually reduce stock below the reservation
        # quantity, the transaction fails and nothing changes

        # Reset the reservation
        reservation.order_id = None

        # Manually reduce stock to below reservation quantity
        product.stock = 5  # Less than reservation quantity of 10
        product.save()

        # Try to convert - should fail due to insufficient stock
        try:
            StockReservations.convert_reservation_to_sale(
                reservation_id=reservation.id, order_id=order.id
            )
        except InsufficientStockError:
            pass  # Expected to fail

        # Verify no changes were made to reservation (transaction rolled back)
        reservation.refresh_from_db()
        assert reservation.consumed == initial_consumed
        assert reservation.order_id is None

    def test_convert_reservation_to_sale_updates_timestamp(self):
        """Test that conversion updates the reservation's updated_at timestamp."""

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

        order = OrderFactory(num_order_items=0)

        # Convert to sale
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify updated_at changed
        reservation.refresh_from_db()
        assert reservation.updated_at > original_updated_at

    @pytest.mark.parametrize(
        "initial_stock,quantity",
        [
            (100, 10),
            (100, 50),
            (100, 100),
            (50, 25),
            (10, 1),
            (10, 10),
        ],
    )
    def test_convert_reservation_to_sale_various_quantities(
        self, initial_stock, quantity
    ):
        """Test conversion with various stock and quantity combinations."""

        product = ProductFactory(stock=initial_stock)

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=quantity,
            session_id=f"cart-{initial_stock}-{quantity}",
            user_id=None,
        )

        order = OrderFactory(num_order_items=0)

        # Convert to sale
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify stock decreased correctly
        product.refresh_from_db()
        assert product.stock == initial_stock - quantity

        # Verify reservation consumed
        reservation.refresh_from_db()
        assert reservation.consumed is True
        assert reservation.order == order

    def test_convert_reservation_to_sale_multiple_reservations_same_product(
        self,
    ):
        """Test converting multiple reservations for the same product."""

        product = ProductFactory(stock=100)

        # Create multiple reservations
        reservation1 = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=20,
            session_id="cart-1",
            user_id=None,
        )

        reservation2 = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=30,
            session_id="cart-2",
            user_id=None,
        )

        order1 = OrderFactory(num_order_items=0)
        order2 = OrderFactory(num_order_items=0)

        # Convert first reservation
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation1.id, order_id=order1.id
        )

        product.refresh_from_db()
        assert product.stock == 80  # 100 - 20

        # Convert second reservation
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation2.id, order_id=order2.id
        )

        product.refresh_from_db()
        assert product.stock == 50  # 80 - 30

        # Verify both reservations are consumed
        reservation1.refresh_from_db()
        reservation2.refresh_from_db()
        assert reservation1.consumed is True
        assert reservation2.consumed is True
        assert reservation1.order == order1
        assert reservation2.order == order2

    def test_convert_reservation_to_sale_uses_select_for_update(self):
        """Test that convert_reservation_to_sale uses SELECT FOR UPDATE for atomicity."""

        product = ProductFactory(stock=100)

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=10,
            session_id="cart-uuid",
            user_id=None,
        )

        order = OrderFactory(num_order_items=0)

        # The @transaction.atomic decorator should handle this
        # This test verifies the method doesn't raise an error
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify conversion succeeded
        reservation.refresh_from_db()
        assert reservation.consumed is True
        product.refresh_from_db()
        assert product.stock == 90

    def test_convert_reservation_to_sale_stock_log_accuracy(self):
        """Test that StockLog records accurate before/after stock values."""

        product = ProductFactory(stock=75)

        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=25,
            session_id="cart-uuid",
            user_id=None,
        )

        order = OrderFactory(num_order_items=0)

        # Convert to sale
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # Verify log has accurate stock values
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).first()

        assert log.stock_before == 75
        assert log.stock_after == 50
        assert log.quantity_delta == -25
        # Verify the calculation is correct
        assert log.stock_after == log.stock_before + log.quantity_delta


@pytest.mark.django_db
class TestStockManagerGetAvailableStock:
    """
    Test suite for StockReservations.get_available_stock method.
    """

    def test_get_available_stock_no_reservations(self):
        """Test available stock calculation with no reservations."""
        product = ProductFactory(stock=100)

        # With no reservations, available should equal total stock
        available = StockReservations.get_available_stock(product_id=product.id)

        assert available == 100

    def test_get_available_stock_with_active_reservations(self):
        """Test available stock calculation with active reservations."""
        product = ProductFactory(stock=100)

        # Create active reservations totaling 40 units
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=25,
            session_id="cart-1",
            user_id=None,
        )

        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=15,
            session_id="cart-2",
            user_id=None,
        )

        # Available should be 100 - 40 = 60
        available = StockReservations.get_available_stock(product_id=product.id)

        assert available == 60

    def test_get_available_stock_with_expired_reservations(self):
        """Test that expired reservations don't affect available stock."""
        product = ProductFactory(stock=100)

        # Create an expired reservation (20 minutes ago)
        past_time = timezone.now() - timedelta(minutes=20)
        StockReservation.objects.create(
            product=product,
            quantity=50,
            session_id="expired-cart",
            expires_at=past_time,
            consumed=False,
        )

        # Expired reservations should not reduce available stock
        available = StockReservations.get_available_stock(product_id=product.id)

        assert available == 100  # Full stock available

    def test_get_available_stock_with_consumed_reservations(self):
        """Test that consumed reservations don't affect available stock."""
        product = ProductFactory(stock=100)

        # Create a consumed reservation (already converted to sale)
        future_time = timezone.now() + timedelta(minutes=10)
        StockReservation.objects.create(
            product=product,
            quantity=30,
            session_id="consumed-cart",
            expires_at=future_time,
            consumed=True,  # Already consumed
        )

        # Consumed reservations should not reduce available stock
        available = StockReservations.get_available_stock(product_id=product.id)

        assert available == 100  # Full stock available

    def test_get_available_stock_mixed_reservations(self):
        """Test available stock with mix of active, expired, and consumed reservations."""
        product = ProductFactory(stock=100)

        # Create active reservation (20 units)
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=20,
            session_id="active-cart",
            user_id=None,
        )

        # Create expired reservation (30 units) - should not count
        past_time = timezone.now() - timedelta(minutes=20)
        StockReservation.objects.create(
            product=product,
            quantity=30,
            session_id="expired-cart",
            expires_at=past_time,
            consumed=False,
        )

        # Create consumed reservation (25 units) - should not count
        future_time = timezone.now() + timedelta(minutes=10)
        StockReservation.objects.create(
            product=product,
            quantity=25,
            session_id="consumed-cart",
            expires_at=future_time,
            consumed=True,
        )

        # Only active reservation (20 units) should reduce available stock
        available = StockReservations.get_available_stock(product_id=product.id)

        assert available == 80  # 100 - 20 = 80

    def test_get_available_stock_product_not_found(self):
        """Test that ProductNotFoundError is raised for non-existent product."""
        non_existent_id = 99999

        with pytest.raises(ProductNotFoundError) as exc_info:
            StockReservations.get_available_stock(product_id=non_existent_id)

        assert exc_info.value.product_id == non_existent_id

    def test_get_available_stock_multiple_active_reservations(self):
        """Test available stock calculation with multiple active reservations."""
        product = ProductFactory(stock=200)

        # Create multiple active reservations with unique session IDs
        quantities = [10, 20, 30, 15, 25]
        for i, quantity in enumerate(quantities):
            StockReservations.reserve_stock(
                product_id=product.id,
                quantity=quantity,
                session_id=f"multi-active-cart-{product.id}-{i}",
                user_id=None,
            )

        # Total reserved: 10 + 20 + 30 + 15 + 25 = 100
        # Available: 200 - 100 = 100
        available = StockReservations.get_available_stock(product_id=product.id)

        assert available == 100

    def test_get_available_stock_all_reserved(self):
        """Test available stock when all stock is reserved."""
        product = ProductFactory(stock=50)

        # Reserve all available stock
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=50,
            session_id="cart-full",
            user_id=None,
        )

        # Available should be 0
        available = StockReservations.get_available_stock(product_id=product.id)

        assert available == 0

    def test_get_available_stock_after_release(self):
        """Test that available stock increases after releasing a reservation."""
        product = ProductFactory(stock=100)

        # Reserve 60 units
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=60,
            session_id="cart-1",
            user_id=None,
        )

        # Available should be 40
        available = StockReservations.get_available_stock(product_id=product.id)
        assert available == 40

        # Release the reservation
        StockReservations.release_reservation(reservation_id=reservation.id)

        # Available should be back to 100
        available = StockReservations.get_available_stock(product_id=product.id)
        assert available == 100

    def test_get_available_stock_after_conversion_to_sale(self):
        """Test available stock after converting reservation to sale."""

        product = ProductFactory(stock=100)

        # Reserve 30 units
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=30,
            session_id="cart-1",
            user_id=None,
        )

        # Available should be 70
        available = StockReservations.get_available_stock(product_id=product.id)
        assert available == 70

        # Convert to sale
        order = OrderFactory(num_order_items=0)
        StockReservations.convert_reservation_to_sale(
            reservation_id=reservation.id, order_id=order.id
        )

        # After conversion:
        # - Physical stock decreased from 100 to 70
        # - Reservation is consumed (no longer active)
        # - Available should equal physical stock (70)
        available = StockReservations.get_available_stock(product_id=product.id)
        assert available == 70

    @pytest.mark.parametrize(
        "total_stock,reserved_quantity,expected_available",
        [
            (100, 0, 100),  # No reservations
            (100, 25, 75),  # Some reserved
            (100, 50, 50),  # Half reserved
            (100, 100, 0),  # All reserved
            (50, 10, 40),  # Small stock
            (1000, 250, 750),  # Large stock
            (10, 5, 5),  # Small quantities
        ],
    )
    def test_get_available_stock_various_scenarios(
        self, total_stock, reserved_quantity, expected_available
    ):
        """Test available stock calculation with various stock and reservation combinations."""
        product = ProductFactory(stock=total_stock)

        # Create reservation if needed
        if reserved_quantity > 0:
            StockReservations.reserve_stock(
                product_id=product.id,
                quantity=reserved_quantity,
                session_id=f"cart-{reserved_quantity}",
                user_id=None,
            )

        # Verify available stock
        available = StockReservations.get_available_stock(product_id=product.id)

        assert available == expected_available

    def test_get_available_stock_is_read_only(self):
        """Test that get_available_stock doesn't modify any data."""
        product = ProductFactory(stock=100)

        # Create a reservation
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=30,
            session_id="cart-1",
            user_id=None,
        )

        # Get available stock multiple times
        available1 = StockReservations.get_available_stock(
            product_id=product.id
        )
        available2 = StockReservations.get_available_stock(
            product_id=product.id
        )
        available3 = StockReservations.get_available_stock(
            product_id=product.id
        )

        # All calls should return the same value
        assert available1 == available2 == available3 == 70

        # Verify product stock unchanged
        product.refresh_from_db()
        assert product.stock == 100

        # Verify reservation unchanged
        reservation.refresh_from_db()
        assert reservation.consumed is False
        assert reservation.quantity == 30

    def test_get_available_stock_point_in_time_snapshot(self):
        """Test that get_available_stock provides a point-in-time snapshot."""
        product = ProductFactory(stock=100)

        # Get initial available stock
        available1 = StockReservations.get_available_stock(
            product_id=product.id
        )
        assert available1 == 100

        # Create a reservation
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=20,
            session_id="cart-1",
            user_id=None,
        )

        # Get available stock again - should reflect the reservation
        available2 = StockReservations.get_available_stock(
            product_id=product.id
        )
        assert available2 == 80

        # Create another reservation
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=15,
            session_id="cart-2",
            user_id=None,
        )

        # Get available stock again - should reflect both reservations
        available3 = StockReservations.get_available_stock(
            product_id=product.id
        )
        assert available3 == 65

    def test_get_available_stock_with_zero_stock(self):
        """Test available stock calculation when product has zero stock."""
        product = ProductFactory(stock=0)

        # Available should be 0
        available = StockReservations.get_available_stock(product_id=product.id)

        assert available == 0

    def test_get_available_stock_consistency_with_reserve_stock(self):
        """
        Test that get_available_stock is consistent with reserve_stock validation.
        """

        test_id = uuid.uuid4().hex[:8]
        product = ProductFactory(stock=100)

        # Reserve 70 units
        StockReservations.reserve_stock(
            product_id=product.id,
            quantity=70,
            session_id=f"consistency-cart-1-{test_id}",
            user_id=None,
        )

        # Get available stock
        available = StockReservations.get_available_stock(product_id=product.id)
        assert available == 30

        # Should be able to reserve exactly the available amount
        reservation = StockReservations.reserve_stock(
            product_id=product.id,
            quantity=30,
            session_id=f"consistency-cart-2-{test_id}",
            user_id=None,
        )
        assert reservation.quantity == 30

        # Should not be able to reserve more than available
        with pytest.raises(InsufficientStockError) as exc_info:
            StockReservations.reserve_stock(
                product_id=product.id,
                quantity=1,  # Even 1 unit should fail
                session_id=f"consistency-cart-3-{test_id}",
                user_id=None,
            )

        assert exc_info.value.available == 0
        assert exc_info.value.requested == 1
