"""Staff send one of an order's emails again.

What an order offers (``emails_due``):

===============================================  ==============================
The order                                        Its emails
===============================================  ==============================
Card, not paid                                   none: it was never announced
Card, paid                                       payment confirmed
Card, part paid back                             payment confirmed, the refund
Card, all paid back, not shipped                 the refund
Cash on delivery, transfer; open                 order received
Transfer, paid back                              the refund
Its pay way deleted                              order received
Shipped, with a tracking number                  confirmation, shipped
Shipped, no tracking                             confirmation
Delivered                                        confirmation, delivered
Completed by staff                               confirmation, completed
Completed by itself, after "delivered"           confirmation, delivered
Canceled, returned, closed as refunded           that status's own
Canceled before it was announced                 none
Returned without a word to the customer          none
A registered receipt whose parcel left           the receipt, besides
A receipt not registered, or waiting             nothing more
A registered credit; one canceled in myDATA      the credit; nothing more
A refund the provider reported failed            nothing more
An email the store turned off                    not offered
A review reminder (marketing)                    never
===============================================  ==============================

A guest and an account get the same; the language is the order's.
"""

from __future__ import annotations

import pytest
from django.utils import timezone

from emails.models import EmailSwitch
from order.enum.status import OrderStatus, PaymentStatus
from order.models.invoice import MyDataStatus
from tests.integration.order.email_again.support import (
    BACK,
    CARD,
    CONFIRMED,
    PAID,
    PART_BACK,
    RECEIVED,
    TRANSFER,
    UNPAID,
    a_credit,
    a_receipt,
    a_refund,
    a_shipped_order,
    an_order,
    keys,
    offered_by,
    quiet,
    report_failed,
)
from user.factories import UserAccountFactory


@pytest.mark.django_db
class TestWhatAnOrderOffers:
    @pytest.mark.parametrize(
        ("made", "offered"),
        [
            (
                {
                    "status": OrderStatus.PENDING,
                    "payment": UNPAID,
                    "settlement": CARD,
                    "confirmed_at": None,
                },
                [],
            ),
            ({"settlement": CARD}, [CONFIRMED]),
            ({"settlement": CARD, "payment": PART_BACK}, [CONFIRMED]),
            ({"settlement": CARD, "payment": BACK}, []),
            ({"payment": UNPAID, "status": OrderStatus.PENDING}, [RECEIVED]),
            ({"payment": UNPAID, "settlement": TRANSFER}, [RECEIVED]),
            ({"payment": PAID, "settlement": TRANSFER}, [RECEIVED]),
            ({"payment": BACK, "settlement": TRANSFER}, []),
            ({"payment": UNPAID, "pay_way": None}, [RECEIVED]),
            ({"status": OrderStatus.SHIPPED}, [RECEIVED]),
            (
                {
                    "status": OrderStatus.SHIPPED,
                    "tracking_number": "TRK-1",
                    "shipping_carrier": "ELTA",
                },
                [RECEIVED, "order.shipped"],
            ),
            (
                {
                    "status": OrderStatus.DELIVERED,
                    "tracking_number": "TRK-1",
                    "shipping_carrier": "ELTA",
                },
                [RECEIVED, "order.delivered"],
            ),
            (
                {"status": OrderStatus.COMPLETED},
                [RECEIVED, "order.completed"],
            ),
            (
                {
                    "status": OrderStatus.COMPLETED,
                    "metadata": quiet("COMPLETED"),
                },
                [RECEIVED, "order.delivered"],
            ),
            (
                {
                    "status": OrderStatus.COMPLETED,
                    "metadata": quiet("COMPLETED", "DELIVERED"),
                },
                [RECEIVED],
            ),
            (
                {
                    "status": OrderStatus.CANCELED,
                    "payment": PaymentStatus.CANCELED,
                },
                ["order.canceled"],
            ),
            (
                {
                    "status": OrderStatus.CANCELED,
                    "payment": PaymentStatus.CANCELED,
                    "confirmed_at": None,
                    "metadata": quiet("CANCELED"),
                },
                [],
            ),
            ({"status": OrderStatus.RETURNED}, ["order.returned"]),
            (
                {
                    "status": OrderStatus.RETURNED,
                    "metadata": quiet("RETURNED"),
                },
                [],
            ),
            (
                {"status": OrderStatus.REFUNDED, "payment": BACK},
                ["order.status_refunded"],
            ),
        ],
    )
    @pytest.mark.parametrize("account", [False, True])
    def test_by_its_state(self, made, offered, account):
        if account:
            made = {**made, "user": UserAccountFactory()}

        assert keys(an_order(**made)) == offered

    def test_each_refund_that_stands(self):
        order = an_order(settlement=CARD, payment=PART_BACK)
        a_refund(order, "10.00")
        report_failed(a_refund(order, "20.00"))

        assert [(each.type_key, each.about) for each in offered_by(order)] == [
            (CONFIRMED, ""),
            ("order.refunded", "€10.00"),
        ]

    @pytest.mark.parametrize(
        ("status", "receipt", "offered"),
        [
            (MyDataStatus.CONFIRMED, {}, [("order.receipt_issued", "INV-1")]),
            (MyDataStatus.PENDING, {}, []),
            (MyDataStatus.REJECTED, {}, []),
            # Issued before the pickup, and the parcel has not left.
            (
                MyDataStatus.CONFIRMED,
                {"movement": {"dispatch_date": "2026-03-15"}},
                [],
            ),
        ],
    )
    def test_a_receipt_the_customer_may_have(self, status, receipt, offered):
        order = an_order(shipped_at=None if receipt else timezone.now())
        a_receipt(order, status, **receipt)

        assert [(each.type_key, each.about) for each in offered_by(order)] == [
            (RECEIVED, ""),
            *offered,
        ]

    @pytest.mark.parametrize(
        ("status", "offered"),
        [
            (MyDataStatus.CONFIRMED, ["CRD-1"]),
            (MyDataStatus.CANCELED, []),
        ],
    )
    def test_a_registered_credit(self, status, offered):
        order = a_shipped_order()
        a_receipt(order)
        a_credit(order, status)

        assert [
            each.about
            for each in offered_by(order)
            if each.type_key == "order.credit_issued"
        ] == offered

    def test_not_one_the_store_turned_off(self):
        EmailSwitch.objects.create(type_key="order.delivered")

        assert keys(an_order(OrderStatus.DELIVERED)) == [RECEIVED]
