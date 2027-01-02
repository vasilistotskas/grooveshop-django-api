"""Helpers for the Viva reversal (1797) webhook tests: a paid order, the
bodies Viva documents, and the dispatcher call."""

from __future__ import annotations

from decimal import Decimal

from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.models.viva_webhook_event import VivaWebhookEvent
from order.webhooks.viva.endpoint import _process_event_in_tenant
from pay_way.factories import PayWayFactory
from tests.utils.viva import (
    REVERSAL_CREATED_EVENT,
    FakeVivaApi,
    retrieve_refund,
    retrieve_transaction,
    reversal_created_event,
)

# The ids of Viva's documented 1797 sample: the refund, the payment it
# reverses, and the order they belong to.
REFUND_ID = REVERSAL_CREATED_EVENT["EventData"]["TransactionId"]
PAYMENT_ID = REVERSAL_CREATED_EVENT["EventData"]["ParentId"]
ORDER_CODE = REVERSAL_CREATED_EVENT["EventData"]["OrderCode"]
CAPTURED = 40.0


def paid_viva_order(*, ledger=True, **kwargs):
    """A paid Viva order. ``ledger=False`` leaves the capture unrecorded."""
    kwargs.setdefault(
        "pay_way", PayWayFactory.create_online_payment("viva_wallet")
    )
    kwargs.setdefault("status", OrderStatus.PROCESSING)
    kwargs.setdefault("payment_status", PaymentStatus.COMPLETED)
    kwargs.setdefault("payment_id", PAYMENT_ID)
    # What it asks and what it owes: the payment is of the whole of it.
    kwargs.setdefault("amount_due", Money(Decimal(str(CAPTURED)), "EUR"))
    kwargs.setdefault("shipping_price", kwargs["amount_due"])
    # The codes this order actually issued: Viva's guidance is to confirm
    # a result with the COMBINATION of OrderCode and TransactionId.
    kwargs.setdefault("metadata", {"viva_order_codes": [str(ORDER_CODE)]})
    order = OrderFactory(num_order_items=0, **kwargs)
    if ledger:
        capture_charge(order, PAYMENT_ID)
    return order


def capture_charge(order, payment_id, amount=CAPTURED):
    """The ledger's record of a payment Viva captured for *order*."""
    return PaymentTransactionFactory(
        order=order,
        provider="viva_wallet",
        provider_reference=payment_id,
        amount=Money(Decimal(str(amount)), "EUR"),
    )


def refund_rows(order):
    return order.payment_transactions.filter(kind=PaymentTransactionKind.REFUND)


def refunded_payment_answer(**overrides):
    """Retrieve Transaction for the payment AFTER it was refunded: Viva
    reads ``R`` on the original, whose amount is still what was captured."""
    return (
        200,
        retrieve_transaction(
            **{
                "amount": CAPTURED,
                "orderCode": ORDER_CODE,
                "statusId": "R",
                **overrides,
            }
        ),
    )


def fake_viva_for_refund(refund_amount=10.0, **refund_overrides):
    """A Viva in which ``REFUND_ID`` refunded ``refund_amount`` of the
    payment; ``refund_overrides`` bend what Retrieve says about it."""
    return FakeVivaApi(
        transactions={
            PAYMENT_ID: refunded_payment_answer(),
            REFUND_ID: (
                200,
                retrieve_refund(
                    amount=refund_amount,
                    order_code=ORDER_CODE,
                    **refund_overrides,
                ),
            ),
        }
    )


def deliver_reversal(*, refund_id=REFUND_ID, parent_id=PAYMENT_ID):
    """Hand the dispatcher the documented 1797 body for this refund."""
    body = reversal_created_event(
        refund_id=refund_id, parent_id=parent_id, order_code=ORDER_CODE
    )
    data = body["EventData"]
    return _process_event_in_tenant(
        order_code=str(data["OrderCode"]),
        event_type_id=body["EventTypeId"],
        event_data=data,
        transaction_id=data["TransactionId"],
        status_id=data["StatusId"],
        txn_hash="deadbeef",
    )


def reversal_outcome(refund_id=REFUND_ID):
    return VivaWebhookEvent.objects.get(
        transaction_id=refund_id, event_type_id=1797
    ).outcome


def assert_nothing_booked(order, refunded_signals, payment_status):
    order.refresh_from_db()
    assert order.payment_status == payment_status
    assert not refund_rows(order).exists()
    assert refunded_signals == []
