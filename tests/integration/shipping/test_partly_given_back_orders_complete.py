"""A delivered order that was paid, and part of which went back to the
customer, completes by itself (#1515), whatever it was paid with: one rule,
``order.lifecycle.confirmation.payment_went_through``.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.core import mail
from djmoney.money import Money

from giftcard.enum import GiftCardTransactionKind
from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction
from loyalty.enum import TransactionType
from loyalty.factories.transaction import PointsTransactionFactory
from loyalty.models.transaction import PointsTransaction
from notification.enum import NotificationTypeEnum
from notification.models.notification import Notification
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderItemFactory, PaymentTransactionFactory
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.payments.offline_settlement import OfflineSettlementService
from order.refunds.service import RefundService
from order.tasks.periodic import complete_paid_delivered_orders
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from tests.integration.shipping.support import (
    AMOUNT,
    CARRIERS,
    COMPLETED,
    DELIVERED,
    PAID,
    PENDING,
    SHIPPED,
    Parcel,
    standing_of,
)
from tests.utils.discounts import snapshot_discounts
from tests.utils.orders import courier_cash_pay_way
from tests.utils.store_settings import switch_store_settings
from tests.utils.stripe_refunds import FakeStripeRefunds
from vat.factories import VatFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

PART = Money(5, "EUR")
PARTLY = PaymentStatus.PARTIALLY_REFUNDED
GIFT, POINTS = "gift card", "points"


def _partly_paid_with(parcel: Parcel, paid_with: str) -> Order:
    """The parcel's order of 25 euros, 5 of them paid with *paid_with*: 20 are
    left for the courier, the card or the bank."""
    order = Order.objects.get(pk=parcel.order.pk)
    OrderItemFactory(
        order=order,
        product=ProductFactory(
            price=PART,
            discount_percent=0,
            points=100,
            vat=VatFactory(value=Decimal(24)),
        ),
        price=PART,
        quantity=1,
        vat_rate=Decimal(24),
    )
    none = Money(0, "EUR")
    Order.objects.filter(pk=order.pk).update(
        payment_method_fee=none,
        amount_due=AMOUNT,
        payment_id="",
        payment_method="",
        gift_card_amount=PART if paid_with == GIFT else none,
        loyalty_discount=PART if paid_with == POINTS else none,
    )
    order.refresh_from_db()
    if paid_with == GIFT:
        GiftCardTransaction.objects.create(
            gift_card=GiftCardFactory(initial_value=PART),
            kind=GiftCardTransactionKind.REDEEM,
            amount=-PART.amount,
            order=order,
        )
    else:
        for kind, points in (
            (TransactionType.EARN, 500),
            (TransactionType.REDEEM, -500),
        ):
            PointsTransactionFactory(
                user=order.user,
                points=points,
                transaction_type=kind,
                reference_order=order
                if kind == TransactionType.REDEEM
                else None,
            )
    snapshot_discounts(order)
    return order


def _goes_back(parcel: Parcel, amount: Money = PART, **how) -> None:
    order = Order.objects.get(pk=parcel.order.pk)
    result = RefundService.refund_order(order, amount, **how)
    assert result.complete


def _not_told_that_it_completed() -> bool:
    """BOX NOW's own message says that the parcel was delivered."""
    return (
        not mail.outbox
        and not Notification.objects.filter(
            notification_type=NotificationTypeEnum.ORDER_COMPLETED
        ).exists()
    )


def _earned(parcel: Parcel) -> list[int]:
    return list(
        PointsTransaction.objects.filter(
            reference_order=parcel.order, transaction_type=TransactionType.EARN
        ).values_list("points", flat=True)
    )


@pytest.mark.parametrize("paid_with", [GIFT, POINTS])
@pytest.mark.parametrize("carrier", CARRIERS)
def test_the_couriers_cash_after_a_part_went_back(
    parcel_of, carrier, paid_with
):
    parcel = parcel_of(carrier, DELIVERED, follows=None)
    _partly_paid_with(parcel, paid_with)
    _goes_back(parcel)
    assert standing_of(parcel) == (DELIVERED, PENDING)

    parcel.pays_out()

    assert standing_of(parcel) == (COMPLETED, PARTLY)
    assert _not_told_that_it_completed()


@pytest.mark.parametrize("paid_with", [GIFT, POINTS])
def test_the_cash_staff_confirm_after_a_part_went_back(parcel_of, paid_with):
    """The window says that it completes the order."""
    parcel = parcel_of("acs", DELIVERED, cash=False, payment=PENDING)
    Order.objects.filter(pk=parcel.order.pk).update(
        pay_way=courier_cash_pay_way()
    )
    _partly_paid_with(parcel, paid_with)
    _goes_back(parcel)

    OfflineSettlementService.confirm_offline_payment(
        Order.objects.get(pk=parcel.order.pk),
        amount=AMOUNT,
        reference="PAYOUT-7",
        courier="ELTA",
        confirmed_by="staff@example.com",
    )

    assert standing_of(parcel) == (COMPLETED, PARTLY)
    assert _not_told_that_it_completed()


def test_a_bank_transfer_after_a_part_went_back(parcel_of):
    parcel = parcel_of("acs", OrderStatus.PENDING, cash=False, payment=PENDING)
    Order.objects.filter(pk=parcel.order.pk).update(
        pay_way=PayWayFactory(settlement=PaySettlement.OFFLINE_TRANSFER),
        tracking_number=parcel.number,
        shipping_carrier="acs",
    )
    _partly_paid_with(parcel, GIFT)
    _goes_back(parcel)
    OfflineSettlementService.confirm_offline_payment(
        Order.objects.get(pk=parcel.order.pk),
        amount=AMOUNT,
        reference="BANK-1",
        courier="",
        confirmed_by="staff@example.com",
    )
    assert standing_of(parcel) == (OrderStatus.PROCESSING, PARTLY)

    parcel.reports("delivered")

    assert standing_of(parcel) == (COMPLETED, PARTLY)


@pytest.mark.parametrize(
    ("back", "stands"),
    [
        (PART, (COMPLETED, PARTLY)),
        # Nothing of the sale is left: it waits for staff, as before.
        (AMOUNT, (DELIVERED, PaymentStatus.REFUNDED)),
    ],
)
def test_a_card_order_refunded_before_its_delivery(parcel_of, back, stands):
    parcel = parcel_of("acs", SHIPPED, cash=False, follows=None)
    Order.objects.filter(pk=parcel.order.pk).update(
        pay_way=PayWayFactory.create_online_payment(),
        payment_method="stripe",
        payment_id="pi_part",
        payment_method_fee=Money(0, "EUR"),
        amount_due=AMOUNT,
    )
    PaymentTransactionFactory(
        order=parcel.order, amount=AMOUNT, provider_reference="pi_part"
    )
    with FakeStripeRefunds():
        _goes_back(parcel, back)

    parcel.reports("delivered")

    assert standing_of(parcel) == stands


@pytest.mark.parametrize("back_first", [True, False])
def test_points_are_earned_once_or_not_at_all(
    parcel_of, django_capture_on_commit_callbacks, back_first
):
    """What went back before the order completed leaves it with none
    (``loyalty.services.reversal_due``); what goes back since takes none."""
    switch_store_settings(LOYALTY_ENABLED=True)
    parcel = parcel_of("acs", DELIVERED, follows=None)
    _partly_paid_with(parcel, GIFT)
    with django_capture_on_commit_callbacks(execute=True):
        if back_first:
            _goes_back(parcel)
        parcel.pays_out()
        if not back_first:
            _goes_back(parcel, repayment_reference="IBAN-1")
    assert standing_of(parcel) == (COMPLETED, PARTLY)
    earned = _earned(parcel)
    # 5.00 with 24% VAT is 6.20: 6 points, and the product's own 100.
    assert earned == ([] if back_first else [106])

    with django_capture_on_commit_callbacks(execute=True):
        parcel.pays_out()
        assert complete_paid_delivered_orders() == {
            "candidates": 0,
            "advanced": 0,
        }

    assert _earned(parcel) == earned


@pytest.mark.parametrize("carrier", CARRIERS)
def test_one_left_at_delivered_is_completed_by_the_hourly_sweep(
    parcel_of, monkeypatch, carrier
):
    """The orders that stood so before the rule counted them."""
    parcel = parcel_of(carrier, DELIVERED, follows=None)
    _partly_paid_with(parcel, GIFT)
    _goes_back(parcel)
    with monkeypatch.context() as before:
        before.setattr(
            OrderLifecycleService,
            "maybe_advance_to_completed",
            lambda order, **_silent: order,
        )
        parcel.pays_out()
    assert standing_of(parcel) == (DELIVERED, PARTLY)

    assert complete_paid_delivered_orders() == {"candidates": 1, "advanced": 1}

    assert standing_of(parcel) == (COMPLETED, PARTLY)
    assert _not_told_that_it_completed()
    assert complete_paid_delivered_orders() == {"candidates": 0, "advanced": 0}


def test_what_never_paid_the_order_does_not_complete_it(parcel_of):
    """A charge that did not match the order was booked for review, and part
    of it refunded: nothing marked the order paid."""
    parcel = parcel_of("acs", DELIVERED, cash=False, payment=PARTLY)
    paid = parcel_of("acs", DELIVERED, cash=False, payment=PAID)
    Order.objects.filter(pk=parcel.order.pk).update(payment_method="")

    assert complete_paid_delivered_orders() == {"candidates": 1, "advanced": 1}

    assert standing_of(parcel) == (DELIVERED, PARTLY)
    assert standing_of(paid) == (COMPLETED, PAID)
