"""A paid order ends in the same state whichever provider reports it.

Three paths settle an order for "payment succeeded": a Stripe PaymentIntent
(``PaymentSettlementService.handle_payment_succeeded``), a paid Stripe
Checkout Session (``stripe_settlement.settle_checkout_session``) and a Viva
payment-created event (``viva_settlement.handle_payment_created``). Each
reads its own event; what follows is one rule, so each case below drives one
provider against the same order and asserts the same outcome.

"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from unittest.mock import patch

import pytest
from djmoney.money import Money

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from order.emails.context import is_paid_online
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import AMOUNT_MISMATCH_FLAG, Order
from order.payments.service import PaymentSettlementService
from order.payments.stripe_settlement import settle_checkout_session
from order.payments.viva_settlement import handle_payment_created
from order.refunds.service import RefundService
from order.webhooks.stripe.payments import announce_stripe_payment_applied
from pay_way.factories import PayWayFactory
from tests.utils.settlement import locked_cart
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.viva import verified_payment

pytestmark = pytest.mark.django_db

PAYMENT_ID = "pay_settle_1"
DISPATCH = "shipping.services.ShippingService.dispatch_create_shipment_task"
DISPATCH_ON_COMMIT = "order.signals.handlers.dispatch_on_commit"

#: provider -> (``Order.payment_method`` written, ledger provider code)
PROVIDERS = {
    "stripe_intent": ("stripe", "stripe"),
    "stripe_session": ("stripe", "stripe"),
    "viva": ("viva_wallet", "viva_wallet"),
}


def _order(**fields):
    order = OrderFactory(
        num_order_items=2,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        payment_id=PAYMENT_ID,
        metadata={"viva_order_codes": ["OC1"]},
    )
    if fields:
        Order.objects.filter(pk=order.pk).update(**fields)
        order.refresh_from_db()
    return order


def _settle_stripe_intent(order: Order) -> None:
    owed = order.calculate_order_total_amount()
    outcome = PaymentSettlementService.handle_payment_succeeded(
        PAYMENT_ID, captured=owed
    )
    announce_stripe_payment_applied(outcome)


def _settle_stripe_session(order: Order) -> None:
    settle_checkout_session(
        order.pk,
        session_id="cs_settle_1",
        payment_intent_id=PAYMENT_ID,
        captured=order.calculate_order_total_amount(),
    )


def _settle_viva(order: Order) -> None:
    with patch(
        "order.payments.viva_settlement.verify_transaction",
        return_value=(PaymentStatus.COMPLETED, verified_payment(order, "OC1")),
    ):
        handle_payment_created(
            order,
            {"StatusId": "F"},
            PAYMENT_ID,
            cart=locked_cart(order),
        )
        # A webhook confirms through the caller; Viva's own path does too.
        OrderLifecycleService.confirm(order)


SETTLE: dict[str, Callable[[Order], None]] = {
    "stripe_intent": _settle_stripe_intent,
    "stripe_session": _settle_stripe_session,
    "viva": _settle_viva,
}


@pytest.fixture(params=sorted(PROVIDERS))
def provider(request) -> str:
    return request.param


class TestTheSameOutcomeForEveryProvider:
    def test_the_order_is_paid_and_processing(self, provider):
        order = _order()
        method, _ = PROVIDERS[provider]
        # ``amount_due`` is the total copied at creation; settlement keeps it.
        owed = order.calculate_order_total_amount()
        order.amount_due = owed
        order.save(update_fields=["amount_due"])

        with patch(DISPATCH):
            SETTLE[provider](order)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert order.status == OrderStatus.PROCESSING
        assert order.payment_id == PAYMENT_ID
        assert order.payment_method == method
        assert order.amount_due == owed
        assert order.confirmed_at is not None

    def test_a_payment_after_part_of_the_gift_card_went_back(self, provider):
        """It is paid and partly refunded, and everything that follows a
        payment still happens."""
        order = _order()
        card = GiftCardFactory(initial_value=Money("20.00", "EUR"))
        for kind, amount in (
            (GiftCardTransactionKind.REDEEM, "-20.00"),
            (GiftCardTransactionKind.REFUND_CREDIT, "5.00"),
        ):
            GiftCardTransaction.objects.create(
                gift_card=card, kind=kind, amount=Decimal(amount), order=order
            )
        order.gift_card_amount = Money("20.00", "EUR")
        order.pay_way = PayWayFactory.create_online_payment()
        order.save(update_fields=["gift_card_amount", "pay_way"])

        with (
            patch(DISPATCH) as dispatch,
            patch("order.signals.handlers.order_paid.send") as paid,
        ):
            SETTLE[provider](order)

        order = Order.objects.get(pk=order.pk)
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
        assert order.status == OrderStatus.PROCESSING
        assert order.confirmed_at is not None
        assert is_paid_online(order)
        dispatch.assert_called_once()
        paid.assert_called_once()
        assert OrderHistory.objects.settlements().filter(order=order).exists()

    def test_the_charge_is_on_the_ledger_once(self, provider):
        order = _order()
        _, ledger_provider = PROVIDERS[provider]

        with patch(DISPATCH):
            SETTLE[provider](order)

        [charge] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        )
        assert charge.provider == ledger_provider
        assert charge.provider_reference == PAYMENT_ID
        assert charge.amount == order.calculate_order_total_amount()

    def test_one_payment_history_entry(self, provider):
        order = _order()

        with patch(DISPATCH):
            SETTLE[provider](order)

        [entry] = OrderHistory.objects.filter(
            order=order, change_type="PAYMENT"
        )
        assert entry.previous_value == {"payment_status": "PENDING"}
        assert entry.new_value["payment_status"] == "COMPLETED"
        assert entry.new_value["payment_id"] == PAYMENT_ID

    def test_one_shipment_is_requested(self, provider):
        order = _order()

        with patch(DISPATCH) as dispatch:
            SETTLE[provider](order)

        dispatch.assert_called_once()

    def test_a_repeat_settles_nothing_twice(self, provider):
        order = _order()

        with patch(DISPATCH):
            SETTLE[provider](order)
            order.refresh_from_db()
            SETTLE[provider](order)

        assert (
            order.payment_transactions.filter(
                kind=PaymentTransactionKind.CHARGE
            ).count()
            == 1
        )
        assert (
            OrderHistory.objects.filter(
                order=order, change_type="PAYMENT"
            ).count()
            == 1
        )

    def test_a_charge_on_a_canceled_order_ships_nothing(self, provider):
        order = _order(
            status=OrderStatus.CANCELED, payment_status=PaymentStatus.CANCELED
        )
        _, ledger_provider = PROVIDERS[provider]
        owed = order.calculate_order_total_amount()

        with patch(DISPATCH) as dispatch, patch("emails.send.send_email"):
            SETTLE[provider](order)

        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED
        assert order.metadata["payments_after_cancel"][-1]["payment_id"] == (
            PAYMENT_ID
        )
        dispatch.assert_not_called()
        [charge] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        )
        assert charge.provider == ledger_provider
        assert charge.provider_reference == PAYMENT_ID
        assert charge.amount == owed

    def test_a_refunded_order_is_not_paid_again(self, provider):
        order = _order(
            status=OrderStatus.DELIVERED,
            payment_status=PaymentStatus.REFUNDED,
        )

        with patch(DISPATCH) as dispatch:
            SETTLE[provider](order)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        dispatch.assert_not_called()

    def test_a_second_payment_leaves_the_first_in_place(self, provider):
        if provider == "stripe_intent":
            pytest.skip("an intent is bound to its order by payment_id")
        order = _order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            payment_id="pay_first",
        )
        # Stripe's intent path finds its order through the intent, which a
        # second payment does not name: bind it the way checkout does.
        order.metadata = {
            **order.metadata,
            "stripe_payment_intent_id": PAYMENT_ID,
        }
        order.save(update_fields=["metadata"])

        with patch(DISPATCH) as dispatch, patch("emails.send.send_email"):
            SETTLE[provider](order)

        order.refresh_from_db()
        assert order.payment_id == "pay_first"
        dispatch.assert_not_called()


class TestWhatTheOldPathsDidDifferently:
    """Each case was a place one path differed from the others; they now
    share the rule."""

    def test_the_customer_is_told_once(self, provider):
        """PENDING to PROCESSING is silent for the customer: the
        confirmation says it, so the status toast must be suppressed."""
        order = _order()

        with patch(DISPATCH):
            SETTLE[provider](order)

        order.refresh_from_db()
        assert order.metadata.get("suppress_status_ws_PROCESSING") is True

    def test_the_customer_gets_one_confirmation_and_no_status_notification(
        self, provider
    ):
        """PENDING to PROCESSING is silent: the confirmation is the one
        message, so no live status notification is queued either."""
        order = _order(
            pay_way=PayWayFactory.create_online_payment("stripe"),
            confirmed_at=None,
        )
        assert order.user_id, "the live notification needs a user to go to"

        with (
            patch(DISPATCH),
            patch(DISPATCH_ON_COMMIT) as queued,
        ):
            SETTLE[provider](order)

        tasks = [call.args[0].name for call in queued.call_args_list]
        assert tasks.count("order.tasks.send_order_confirmation_email") == 1
        assert "notify_order_status_changed_live" not in tasks

    def test_a_repeat_requests_no_second_shipment(self, provider):
        order = _order()

        with patch(DISPATCH) as dispatch:
            SETTLE[provider](order)
            order.refresh_from_db()
            SETTLE[provider](order)

        dispatch.assert_called_once()

    def test_no_shipment_for_an_order_with_no_delivery_ahead(self, provider):
        order = _order(
            status=OrderStatus.SHIPPED, payment_status=PaymentStatus.FAILED
        )

        with patch(DISPATCH) as dispatch:
            SETTLE[provider](order)

        dispatch.assert_not_called()

    def test_the_mismatched_charge_is_booked_on_the_ledger(self, provider):
        """The money moved, so every path books it and flags the order."""
        order = _order()
        short = order.calculate_order_total_amount() - Money(1, "EUR")

        with patch(DISPATCH), patch("emails.send.send_email"):
            if provider == "stripe_intent":
                PaymentSettlementService.handle_payment_succeeded(
                    PAYMENT_ID, captured=short
                )
            elif provider == "stripe_session":
                settle_checkout_session(
                    order.pk,
                    session_id="cs_short",
                    payment_intent_id=PAYMENT_ID,
                    captured=short,
                )
            else:
                with patch(
                    "order.payments.viva_settlement.verify_transaction",
                    return_value=(
                        PaymentStatus.COMPLETED,
                        verified_payment(
                            order, "OC1", amount=float(short.amount)
                        ),
                    ),
                ):
                    handle_payment_created(
                        order,
                        {"StatusId": "F"},
                        PAYMENT_ID,
                        cart=locked_cart(order),
                    )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING
        assert order.metadata[AMOUNT_MISMATCH_FLAG]["transaction_id"] == (
            PAYMENT_ID
        )
        [booked] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        )
        assert booked.amount == short


class TestAMismatchedChargeRefundedInPart:
    """It is under review and never paid the order, although the refund
    leaves its payment PARTIALLY_REFUNDED."""

    def test_it_is_not_announced_as_paid(self):
        order = _order(
            pay_way=PayWayFactory.create_online_payment("stripe"),
            confirmed_at=None,
            payment_method="",
        )
        short = order.calculate_order_total_amount() - Money(1, "EUR")

        with (
            patch(DISPATCH),
            patch("emails.send.send_email"),
            patch("order.signals.handlers.order_paid.send") as paid,
            FakeStripeRefunds(),
        ):
            PaymentSettlementService.handle_payment_succeeded(
                PAYMENT_ID, captured=short
            )
            RefundService.refund_order(
                Order.objects.get(pk=order.pk), Money(1, "EUR"), reason="part"
            )
            order = Order.objects.get(pk=order.pk)
            assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
            assert order.payment_method == ""

            assert OrderLifecycleService.confirm(order) is False
            assert not is_paid_online(order)
            OrderLifecycleService.update_order_status(
                order, OrderStatus.PROCESSING
            )

        paid.assert_not_called()
        assert Order.objects.get(pk=order.pk).confirmed_at is None


class TestAChargeInAnotherCurrency:
    """The ledger holds one currency per order: a foreign charge is flagged
    and booked by no provider (``test_foreign_currency_payment.py``)."""

    def test_the_order_is_not_paid_and_nothing_is_booked(self, provider):
        order = _order()
        owed = order.calculate_order_total_amount()
        foreign = Money(owed.amount, "USD")

        with patch(DISPATCH), patch("emails.send.send_email"):
            if provider == "stripe_intent":
                PaymentSettlementService.handle_payment_succeeded(
                    PAYMENT_ID, captured=foreign
                )
            elif provider == "stripe_session":
                settle_checkout_session(
                    order.pk,
                    session_id="cs_usd",
                    payment_intent_id=PAYMENT_ID,
                    captured=foreign,
                )
            else:
                with patch(
                    "order.payments.viva_settlement.verify_transaction",
                    return_value=(
                        PaymentStatus.COMPLETED,
                        verified_payment(order, "OC1", currency="USD"),
                    ),
                ):
                    handle_payment_created(
                        order,
                        {"StatusId": "F"},
                        PAYMENT_ID,
                        cart=locked_cart(order),
                    )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING
        assert not order.payment_transactions.exists()
        assert AMOUNT_MISMATCH_FLAG in order.metadata
