"""A Viva payment-created (1796) settles an order only when the verified
transaction states its amount AND currency and both are the order's.

Both checks used to be skipped when the field was missing, so a
transaction that reported neither settled the order on status alone.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import AMOUNT_MISMATCH_FLAG
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments.viva_settlement import (
    OUTCOME_NOT_RECORDED,
    handle_payment_created,
)
from pay_way.factories import PayWayFactory
from tests.utils.settlement import locked_cart

pytestmark = pytest.mark.django_db

ORDER_CODE = "7000000000000001"


@pytest.fixture
def order():
    return OrderFactory(
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        num_order_items=2,
        pay_way=PayWayFactory.create_online_payment("viva_wallet"),
        metadata={"viva_order_codes": [ORDER_CODE]},
    )


def _deliver(order, **overrides):
    owed = order.calculate_order_total_amount()
    data = {
        "amount": float(owed.amount),
        "currency": str(owed.currency),
        "order_code": ORDER_CODE,
        **overrides,
    }
    with patch(
        "order.payments.viva_settlement.verify_transaction",
        return_value=(PaymentStatus.COMPLETED, data),
    ):
        return handle_payment_created(
            order, {"StatusId": "F"}, "txn-1", cart=locked_cart(order)
        )


def test_a_transaction_that_states_both_settles_the_order(order):
    _deliver(order)

    order.refresh_from_db()
    assert order.payment_status == PaymentStatus.COMPLETED


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount": None},
        {"amount": "not-a-number"},
        {"currency": None},
        {"currency": ""},
    ],
    ids=["no amount", "unreadable amount", "no currency", "blank currency"],
)
def test_a_transaction_missing_either_is_refused_and_flagged(order, overrides):
    with patch("emails.send.send_email") as alert:
        outcome = _deliver(order, **overrides)

    order.refresh_from_db()
    assert outcome == VivaWebhookEvent.OUTCOME_SKIPPED
    assert order.payment_status == PaymentStatus.PENDING
    assert AMOUNT_MISMATCH_FLAG in order.metadata, (
        "the customer was charged: the order is flagged, not auto-canceled"
    )
    alert.assert_called_once()


def test_a_missing_currency_flag_keeps_the_amount_viva_stated(order):
    owed = order.calculate_order_total_amount()

    with patch("emails.send.send_email"):
        _deliver(order, currency=None)

    order.refresh_from_db()
    flag = order.metadata[AMOUNT_MISMATCH_FLAG]
    assert flag["verified_amount"] == (
        f"{float(owed.amount)} (no currency stated)"
    )
    assert flag["expected_amount"] == str(owed)


def test_nothing_stated_is_said_plainly_in_the_flag(order):
    owed = order.calculate_order_total_amount()

    with patch("emails.send.send_email"):
        _deliver(order, currency=None, amount=None)

    order.refresh_from_db()
    flag = order.metadata[AMOUNT_MISMATCH_FLAG]
    assert flag["verified_amount"] == "no amount and no currency stated"
    assert flag["expected_amount"] == str(owed)


def test_a_missing_amount_flag_names_the_currency_and_the_order_total(order):
    owed = order.calculate_order_total_amount()

    with patch("emails.send.send_email"):
        _deliver(order, amount=None)

    order.refresh_from_db()
    flag = order.metadata[AMOUNT_MISMATCH_FLAG]
    assert flag["verified_amount"] == f"no amount stated ({owed.currency})"
    assert flag["expected_amount"] == str(owed)


@pytest.mark.parametrize(
    "overrides",
    [{"amount": None}, {"currency": None}],
    ids=["amount", "currency"],
)
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (PaymentStatus.FAILED, VivaWebhookEvent.OUTCOME_SKIPPED),
        (PaymentStatus.PENDING, OUTCOME_NOT_RECORDED),
    ],
    ids=["failed", "pending"],
)
def test_a_transaction_not_completed_is_not_flagged(
    order, overrides, status, expected
):
    owed = order.calculate_order_total_amount()
    data = {
        "amount": float(owed.amount),
        "currency": str(owed.currency),
        "order_code": ORDER_CODE,
        **overrides,
    }
    with (
        patch(
            "order.payments.viva_settlement.verify_transaction",
            return_value=(status, data),
        ),
        patch("emails.send.send_email") as alert,
    ):
        outcome = handle_payment_created(
            order, {"StatusId": "F"}, "txn-1", cart=locked_cart(order)
        )

    order.refresh_from_db()
    assert outcome == expected
    assert AMOUNT_MISMATCH_FLAG not in order.metadata
    assert "unbooked_payment_ids" not in order.metadata
    alert.assert_not_called()
