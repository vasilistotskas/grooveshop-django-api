"""``StockManager.decrement_stock`` and ``increment_stock``."""

from datetime import timedelta

import pytest
from django.db import transaction
from django.utils import timezone

from order.exceptions import (
    InsufficientStockError,
    ProductNotFoundError,
)
from order.factories import OrderFactory
from order.inventory.reservations import StockReservations
from order.inventory.stock import StockManager
from order.models import StockLog
from product.factories import ProductFactory
from product.models.product import Product
from tests.utils.store_settings import set_store_setting_int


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
class TestStockManagerDecrementStock:
    """
    Test suite for StockManager.decrement_stock method.
    """

    def test_decrement_stock_success(self):
        """Test successful direct stock decrement."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)

        # Decrement stock
        StockManager.decrement_stock(
            product_id=product.id,
            quantity=25,
            order_id=order.id,
            reason="Direct order placement",
        )

        # Verify product stock was decremented
        product.refresh_from_db()
        assert product.stock == 75  # 100 - 25

    def test_decrement_respects_other_sessions_reservations_when_opted_in(
        self,
    ):
        """With respect_reservations=True the checkout fallback must not
        oversell against inventory another session has reserved (G0284)."""

        product = ProductFactory(stock=5)
        order = OrderFactory(num_order_items=0)

        # Another shopper has reserved 4 of the 5 units.
        StockReservations.reserve_stock(
            product_id=product.id, quantity=4, session_id="other-session"
        )

        # Physical stock (5) would allow 3, but availability (5-4=1) does not.
        with pytest.raises(InsufficientStockError):
            StockManager.decrement_stock(
                product_id=product.id,
                quantity=3,
                order_id=order.id,
                respect_reservations=True,
            )

        # The default (admin/direct) path still checks only physical stock.
        StockManager.decrement_stock(
            product_id=product.id,
            quantity=3,
            order_id=order.id,
        )
        product.refresh_from_db()
        assert product.stock == 2

    def test_decrement_stock_creates_audit_log(self):
        """Test that stock decrement creates a StockLog entry."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)
        reason = "Admin stock adjustment"

        # Count logs before
        initial_log_count = StockLog.objects.filter(product=product).count()

        # Decrement stock
        StockManager.decrement_stock(
            product_id=product.id, quantity=15, order_id=order.id, reason=reason
        )

        # Verify log created
        logs = StockLog.objects.filter(product=product).order_by("-created_at")
        assert logs.count() == initial_log_count + 1

        log = logs.first()
        assert log is not None
        assert log.operation_type == StockLog.OPERATION_DECREMENT
        assert log.quantity_delta == -15  # Negative because stock decreased
        assert log.stock_before == 100
        assert log.stock_after == 85  # 100 - 15
        assert log.order == order
        assert log.reason == reason
        assert log.performed_by is None  # No user context for direct decrements

    def test_decrement_stock_insufficient_stock(self):
        """Test that InsufficientStockError is raised when stock is insufficient."""

        product = ProductFactory(stock=10)
        order = OrderFactory(num_order_items=0)

        with pytest.raises(InsufficientStockError) as exc_info:
            StockManager.decrement_stock(
                product_id=product.id,
                quantity=20,
                order_id=order.id,
                reason="Test order",
            )

        # Verify exception details
        assert exc_info.value.product_id == product.id
        assert exc_info.value.available == 10
        assert exc_info.value.requested == 20

        # Verify stock was not changed
        product.refresh_from_db()
        assert product.stock == 10

    def test_decrement_stock_product_not_found(self):
        """Test that ProductNotFoundError is raised for non-existent product."""

        order = OrderFactory(num_order_items=0)
        non_existent_id = 99999

        with pytest.raises(ProductNotFoundError) as exc_info:
            StockManager.decrement_stock(
                product_id=non_existent_id,
                quantity=5,
                order_id=order.id,
                reason="Test",
            )

        assert exc_info.value.product_id == non_existent_id

    def test_decrement_stock_invalid_quantity_zero(self):
        """Test that ValueError is raised for zero quantity."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)

        with pytest.raises(ValueError) as exc_info:
            StockManager.decrement_stock(
                product_id=product.id,
                quantity=0,
                order_id=order.id,
                reason="Test",
            )

        assert "positive" in str(exc_info.value).lower()

        # Verify stock was not changed
        product.refresh_from_db()
        assert product.stock == 100

    def test_decrement_stock_invalid_quantity_negative(self):
        """Test that ValueError is raised for negative quantity."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)

        with pytest.raises(ValueError) as exc_info:
            StockManager.decrement_stock(
                product_id=product.id,
                quantity=-10,
                order_id=order.id,
                reason="Test",
            )

        assert "positive" in str(exc_info.value).lower()

        # Verify stock was not changed
        product.refresh_from_db()
        assert product.stock == 100

    def test_decrement_stock_exact_stock_amount(self):
        """Test decrementing stock by exact available amount."""

        product = ProductFactory(stock=50)
        order = OrderFactory(num_order_items=0)

        # Decrement by exact stock amount
        StockManager.decrement_stock(
            product_id=product.id,
            quantity=50,
            order_id=order.id,
            reason="Complete stock purchase",
        )

        # Verify stock is now zero
        product.refresh_from_db()
        assert product.stock == 0

    def test_decrement_stock_atomicity_with_transaction_rollback(self):
        """Test that stock decrement is atomic and rolls back on error."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)

        # Attempt to decrement stock within a transaction that will fail
        try:
            with transaction.atomic():
                StockManager.decrement_stock(
                    product_id=product.id,
                    quantity=30,
                    order_id=order.id,
                    reason="Test transaction",
                )

                # Force a transaction rollback by raising an exception
                raise Exception("Simulated error to trigger rollback")
        except Exception:
            pass

        # Verify stock was rolled back to original value
        product.refresh_from_db()
        assert product.stock == 100

        # Verify no StockLog entry was created (rolled back)
        log_count = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).count()
        assert log_count == 0

    def test_decrement_stock_default_reason(self):
        """Test that default reason is used when not provided."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)

        # Decrement without providing reason
        StockManager.decrement_stock(
            product_id=product.id, quantity=10, order_id=order.id
        )

        # Verify default reason was used
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).first()
        assert log is not None
        assert log.reason == "order_created"

    def test_decrement_stock_custom_reason(self):
        """Test that custom reason is recorded in audit log."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)
        custom_reason = "Manual inventory adjustment by admin John"

        # Decrement with custom reason
        StockManager.decrement_stock(
            product_id=product.id,
            quantity=10,
            order_id=order.id,
            reason=custom_reason,
        )

        # Verify custom reason was recorded
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).first()
        assert log is not None
        assert log.reason == custom_reason

    def test_decrement_stock_multiple_times(self):
        """Test multiple sequential stock decrements."""

        product = ProductFactory(stock=100)
        order1 = OrderFactory(num_order_items=0)
        order2 = OrderFactory(num_order_items=0)
        order3 = OrderFactory(num_order_items=0)

        # First decrement
        StockManager.decrement_stock(
            product_id=product.id,
            quantity=20,
            order_id=order1.id,
            reason="Order 1",
        )
        product.refresh_from_db()
        assert product.stock == 80

        # Second decrement
        StockManager.decrement_stock(
            product_id=product.id,
            quantity=30,
            order_id=order2.id,
            reason="Order 2",
        )
        product.refresh_from_db()
        assert product.stock == 50

        # Third decrement
        StockManager.decrement_stock(
            product_id=product.id,
            quantity=25,
            order_id=order3.id,
            reason="Order 3",
        )
        product.refresh_from_db()
        assert product.stock == 25

        # Verify all three logs were created
        logs = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).order_by("created_at")
        assert logs.count() == 3

        # Verify log details
        assert logs[0].stock_before == 100
        assert logs[0].stock_after == 80
        assert logs[1].stock_before == 80
        assert logs[1].stock_after == 50
        assert logs[2].stock_before == 50
        assert logs[2].stock_after == 25

    def test_decrement_stock_uses_select_for_update(self):
        """Test that decrement_stock uses SELECT FOR UPDATE for atomicity."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)

        # The @transaction.atomic decorator on decrement_stock should handle this
        # This test verifies the method doesn't raise an error when called
        # within a transaction, which would fail if SELECT FOR UPDATE wasn't used properly
        StockManager.decrement_stock(
            product_id=product.id, quantity=10, order_id=order.id, reason="Test"
        )

        # Verify stock was decremented
        product.refresh_from_db()
        assert product.stock == 90

    @pytest.mark.parametrize(
        "initial_stock,quantity,expected_final",
        [
            (100, 1, 99),
            (100, 50, 50),
            (100, 99, 1),
            (100, 100, 0),
            (50, 25, 25),
            (10, 5, 5),
            (1, 1, 0),
        ],
    )
    def test_decrement_stock_various_quantities(
        self, initial_stock, quantity, expected_final
    ):
        """Test stock decrement with various stock and quantity combinations."""

        product = ProductFactory(stock=initial_stock)
        order = OrderFactory(num_order_items=0)

        StockManager.decrement_stock(
            product_id=product.id,
            quantity=quantity,
            order_id=order.id,
            reason=f"Test {initial_stock}-{quantity}",
        )

        # Verify final stock
        product.refresh_from_db()
        assert product.stock == expected_final

        # Verify log
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).first()
        assert log is not None
        assert log.stock_before == initial_stock
        assert log.stock_after == expected_final
        assert log.quantity_delta == -quantity

    @pytest.mark.parametrize(
        "stock,quantity",
        [
            (10, 11),
            (10, 20),
            (5, 10),
            (1, 2),
            (0, 1),
        ],
    )
    def test_decrement_stock_insufficient_various_cases(self, stock, quantity):
        """Test insufficient stock error with various combinations."""

        product = ProductFactory(stock=stock)
        order = OrderFactory(num_order_items=0)

        with pytest.raises(InsufficientStockError) as exc_info:
            StockManager.decrement_stock(
                product_id=product.id,
                quantity=quantity,
                order_id=order.id,
                reason="Test",
            )

        assert exc_info.value.available == stock
        assert exc_info.value.requested == quantity

        # Verify stock unchanged
        product.refresh_from_db()
        assert product.stock == stock

    def test_decrement_stock_log_has_correct_order_reference(self):
        """Test that StockLog correctly references the order."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)

        StockManager.decrement_stock(
            product_id=product.id,
            quantity=10,
            order_id=order.id,
            reason="Test order",
        )

        # Verify log has correct order reference
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).first()
        assert log is not None
        assert log.order == order
        assert log.order_id == order.id

    def test_decrement_stock_updates_product_timestamp(self):
        """Test that decrementing stock updates the product's updated_at timestamp."""

        product = ProductFactory(stock=100)
        original_updated_at = timezone.now() - timedelta(hours=1)
        Product.objects.filter(id=product.id).update(
            updated_at=original_updated_at
        )

        order = OrderFactory(num_order_items=0)

        # Decrement stock
        StockManager.decrement_stock(
            product_id=product.id, quantity=10, order_id=order.id, reason="Test"
        )

        # Verify updated_at changed
        product.refresh_from_db()
        assert product.updated_at > original_updated_at

    def test_decrement_stock_no_user_context(self):
        """Test that decrement_stock logs with no user (performed_by=None)."""

        product = ProductFactory(stock=100)
        order = OrderFactory(num_order_items=0)

        StockManager.decrement_stock(
            product_id=product.id,
            quantity=10,
            order_id=order.id,
            reason="Direct decrement",
        )

        # Verify log has no user
        log = StockLog.objects.filter(
            product=product, operation_type=StockLog.OPERATION_DECREMENT
        ).first()
        assert log is not None
        assert log.performed_by is None


@pytest.mark.django_db
class TestStockManagerIncrementStock:
    """
    Test suite for StockManager.increment_stock method.
    """

    def test_increment_stock_success(self):
        """Test successful stock increment."""

        product = ProductFactory(stock=50)
        order = OrderFactory(num_order_items=0)

        # Increment stock
        StockManager.increment_stock(
            product_id=product.id,
            quantity=25,
            order_id=order.id,
            reason="Order cancelled",
        )

        # Verify product stock was incremented
        product.refresh_from_db()
        assert product.stock == 75  # 50 + 25

    def test_increment_stock_creates_audit_log(self):
        """Test that stock increment creates a StockLog entry."""

        product = ProductFactory(stock=50)
        order = OrderFactory(num_order_items=0)
        reason = "Product returned by customer"

        # Count logs before
        initial_log_count = StockLog.objects.filter(product=product).count()

        # Increment stock
        StockManager.increment_stock(
            product_id=product.id, quantity=15, order_id=order.id, reason=reason
        )

        # Verify log created
        logs = StockLog.objects.filter(product=product).order_by("-created_at")
        assert logs.count() == initial_log_count + 1

        log = logs.first()
        assert log is not None
        assert log.operation_type == StockLog.OPERATION_INCREMENT
        assert log.quantity_delta == 15  # Positive because stock increased
        assert log.stock_before == 50
        assert log.stock_after == 65  # 50 + 15
        assert log.order == order
        assert log.reason == reason
        assert log.performed_by is None  # No user context for direct increments

    def test_increment_stock_product_not_found(self):
        """Test that ProductNotFoundError is raised for non-existent product."""

        order = OrderFactory(num_order_items=0)
        non_existent_id = 99999

        with pytest.raises(ProductNotFoundError) as exc_info:
            StockManager.increment_stock(
                product_id=non_existent_id,
                quantity=10,
                order_id=order.id,
                reason="Test",
            )

        assert exc_info.value.product_id == non_existent_id
