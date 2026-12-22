from decimal import Decimal
from unittest.mock import patch

import pytest
from django.conf import settings
from django.test import TestCase
from djmoney.money import Money

from order.checkout.shipping_quote import ShippingQuote
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import OrderCancellationError, PaymentError
from order.factories import PaymentTransactionFactory
from order.factories.order import OrderFactory
from order.inventory.stock import StockManager
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.service import OrderLifecycleService
from order.lifecycle.tracking import add_tracking_info
from order.payments.payment_poll import PaymentPollService
from order.refunds.service import RefundResult, RefundService
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from tests.utils.shipping import enable_rate
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.assert_english


def _eur(amount: str) -> Money:
    return Money(Decimal(amount), settings.DEFAULT_CURRENCY)


class OrderServiceTestCase(TestCase):
    def test_get_order_by_id(self):
        order = OrderFactory(num_order_items=0)

        self.assertEqual(
            OrderLifecycleService.get_order_by_id(order.id).id, order.id
        )

    def test_get_order_by_uuid(self):
        order = OrderFactory(num_order_items=0)

        result = OrderLifecycleService.get_order_by_uuid(str(order.uuid))

        self.assertEqual(result.id, order.id)

    def test_get_user_orders_returns_only_that_users_orders(self):
        user = UserAccountFactory(num_addresses=0)
        own = [OrderFactory(user=user, num_order_items=0) for _ in range(2)]
        OrderFactory(
            user=UserAccountFactory(num_addresses=0), num_order_items=0
        )

        result = OrderLifecycleService.get_user_orders(user.id)

        self.assertEqual({o.id for o in result}, {o.id for o in own})

    @patch("order.signals.order_canceled.send")
    def test_cancel_order_restores_the_stock_it_took(self, _mock_signal):
        order = OrderFactory(status=OrderStatus.PENDING, num_order_items=0)
        product = ProductFactory(stock=10)
        order.items.create(product=product, price=_eur("50.00"), quantity=3)
        # Take the stock the way checkout does. A raw ``product.stock = 7``
        # is indistinguishable from an admin editing the product: it logs
        # against no order (src/product/signals.py), and cancelling an order
        # must not hand back stock some other actor removed.
        StockManager.decrement_stock(
            product_id=product.id,
            quantity=3,
            order_id=order.id,
            reason="test: order created",
        )

        canceled_order, refund_info = OrderCancellation.cancel_order(
            order=order, reason="Test cancellation", refund_payment=False
        )

        self.assertEqual(canceled_order.status, OrderStatus.CANCELED)
        self.assertIsNone(refund_info)
        product.refresh_from_db()
        self.assertEqual(product.stock, 10)

    @patch("order.signals.handlers.order_canceled.send")
    def test_cancel_paid_order_refunds_it(self, _mock_signal):
        order = OrderFactory(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.COMPLETED,
            payment_id="test_payment_123",
            amount_due=_eur("100.00"),
            num_order_items=0,
        )
        order.items.create(
            product=ProductFactory(stock=10), price=_eur("50.00"), quantity=2
        )

        with patch.object(RefundService, "refund_order") as mock_refund:
            mock_refund.return_value = RefundResult(
                refunded=_eur("100.00"), refund_ids=("refund_123",)
            )
            canceled_order, refund_info = OrderCancellation.cancel_order(
                order=order, reason="Customer requested", refund_payment=True
            )

        self.assertEqual(canceled_order.status, OrderStatus.CANCELED)
        self.assertTrue(refund_info["refunded"])
        self.assertEqual(refund_info["refund_id"], "refund_123")
        mock_refund.assert_called_once()

    def test_shipping_cost_is_waived_above_the_free_threshold(self):
        order = OrderFactory(num_order_items=0)
        enable_rate(
            order.country,
            provider_code="flat_rate",
            price=Decimal("5.00"),
            free_shipping_threshold=Decimal("100.00"),
        )

        def quote(order_value):
            return ShippingQuote.shipping_cost(
                order_value=order_value,
                country_id=order.country_id,
                shipping_provider_code="flat_rate",
                shipping_kind="home_delivery",
            ).price

        self.assertEqual(quote(_eur("49.99")), _eur("5.00"))
        self.assertEqual(quote(_eur("500.00")), _eur("0.00"))

    @patch("order.payments.payment.get_payment_provider")
    def test_refund_order_full(self, mock_get_provider):
        order = OrderFactory(
            payment_status=PaymentStatus.COMPLETED,
            payment_id="test_payment_123",
            amount_due=_eur("100.00"),
            num_order_items=0,
        )
        PaymentTransactionFactory(
            order=order,
            amount=_eur("100.00"),
            provider_reference="test_payment_123",
        )
        mock_get_provider.return_value.refund_payment.return_value = (
            True,
            {"refund_id": "refund_123", "amount": "100.00"},
        )

        result = RefundService.refund_order(
            order=order, amount=None, reason="Test refund"
        )

        self.assertTrue(result.complete)
        self.assertEqual(result.refunded, _eur("100.00"))
        self.assertEqual(result.refund_ids, ("refund_123",))
        self.assertEqual(order.payment_status, PaymentStatus.REFUNDED)
        [refund] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.REFUND
        )
        self.assertEqual(refund.provider_reference, "refund_123")
        self.assertEqual(refund.amount, _eur("100.00"))
        self.assertEqual(refund.description, "Test refund")

    @patch("order.payments.payment.get_payment_provider")
    def test_refund_order_partial(self, mock_get_provider):
        order = OrderFactory(
            payment_status=PaymentStatus.COMPLETED,
            payment_id="test_payment_123",
            amount_due=_eur("100.00"),
            num_order_items=0,
        )
        PaymentTransactionFactory(
            order=order,
            amount=_eur("100.00"),
            provider_reference="test_payment_123",
        )
        mock_get_provider.return_value.refund_payment.return_value = (
            True,
            {"refund_id": "refund_456", "amount": "25.00"},
        )

        result = RefundService.refund_order(
            order=order, amount=_eur("25.00"), reason="Partial refund"
        )

        self.assertTrue(result.complete)
        self.assertEqual(result.refunded, _eur("25.00"))
        self.assertEqual(order.payment_status, PaymentStatus.PARTIALLY_REFUNDED)
        [refund] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.REFUND
        )
        self.assertEqual(refund.amount, _eur("25.00"))

    def test_refund_order_refuses_an_unpaid_order(self):
        # An ONLINE pay way, explicitly: OrderFactory picks a random one, and
        # an unpaid cash-on-delivery order is refused with its own message
        # (tests/integration/order/test_cod_refund.py).
        order = OrderFactory(
            payment_status=PaymentStatus.PENDING,
            payment_id="test_payment_123",
            pay_way=PayWayFactory.create_online_payment(),
            num_order_items=0,
        )

        with self.assertRaises(PaymentError) as context:
            RefundService.refund_order(order=order)

        self.assertIn(
            "This order has not been paid yet.", str(context.exception)
        )

    @patch("order.payments.payment.get_payment_provider")
    def test_get_payment_status_persists_the_provider_status(
        self, mock_get_provider
    ):
        order = OrderFactory(
            payment_id="test_payment_123",
            payment_status=PaymentStatus.PENDING,
            status=OrderStatus.PENDING,
            num_order_items=0,
            pay_way=PayWayFactory(
                provider_code="stripe", settlement=PaySettlement.ONLINE
            ),
        )
        owed = order.calculate_order_total_amount()
        mock_get_provider.return_value.get_payment_status.return_value = (
            PaymentStatus.COMPLETED,
            {
                "payment_id": "test_payment_123",
                "raw_status": "succeeded",
                "provider": "stripe",
                "amount": float(owed.amount),
                "currency": str(owed.currency),
            },
        )

        status_enum, status_data = PaymentPollService.get_payment_status(order)

        self.assertEqual(status_enum, PaymentStatus.COMPLETED)
        self.assertEqual(status_data["payment_id"], "test_payment_123")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.COMPLETED)

    def test_add_tracking_info_ships_a_processing_order(self):
        order = OrderFactory(status=OrderStatus.PROCESSING, num_order_items=0)

        updated_order = add_tracking_info(
            order=order,
            tracking_number="TRACK123",
            shipping_carrier="DHL",
            auto_update_status=True,
        )

        self.assertEqual(updated_order.tracking_number, "TRACK123")
        self.assertEqual(updated_order.shipping_carrier, "DHL")
        self.assertEqual(updated_order.status, OrderStatus.SHIPPED)

    def test_add_tracking_info_decides_from_the_locked_row_not_a_stale_copy(
        self,
    ):
        """A carrier sync shipped the order after the caller read it as
        PENDING: the tracking is kept and nothing tries PENDING ->
        PROCESSING on a SHIPPED order."""
        stale = OrderFactory(status=OrderStatus.PENDING, num_order_items=0)
        type(stale).objects.filter(pk=stale.pk).update(
            status=OrderStatus.SHIPPED
        )

        updated_order = add_tracking_info(
            order=stale,
            tracking_number="TRACK456",
            shipping_carrier="acs",
            auto_update_status=True,
        )

        self.assertEqual(updated_order.status, OrderStatus.SHIPPED)
        stale.refresh_from_db()
        self.assertEqual(stale.tracking_number, "TRACK456")
        self.assertEqual(stale.shipping_carrier, "acs")
        # The PENDING branch never ran: no PROCESSING hop was prepared.
        self.assertNotIn("suppress_status_ws_PROCESSING", stale.metadata or {})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status",
    [
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
        OrderStatus.COMPLETED,
        OrderStatus.CANCELED,
        OrderStatus.RETURNED,
        OrderStatus.REFUNDED,
    ],
)
def test_cancel_order_refuses_an_order_past_processing(status):
    order = OrderFactory(status=status, num_order_items=0)

    with pytest.raises(OrderCancellationError, match="cannot be canceled"):
        OrderCancellation.cancel_order(order=order, refund_payment=False)

    order.refresh_from_db()
    assert order.status == status
