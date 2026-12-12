"""Viva webhook reversal (1797) handling, part one (G0275, #135): what a
refund event books and what it skips.

The 1797 tests run the dispatcher against Viva's DOCUMENTED payloads and
fake only the HTTP boundary (``tests/utils/viva.py``), never our own
verifier. Part two: ``test_viva_reversal_webhook_reads.py``.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import AMOUNT_MISMATCH_FLAG
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments import payment_hold
from order.payments.viva_settlement import handle_payment_created
from order.refunds.service import RefundService
from order.webhooks.viva.reversals import _handle_reversal_created
from tests.utils.settlement import locked_cart
from tests.utils.viva import (
    CANCEL_SUCCESS,
    FakeVivaApi,
    retrieve_refund,
    reversal_created_event,
    verified_payment,
)
from tests.utils.viva_reversal import (
    CAPTURED,
    ORDER_CODE,
    PAYMENT_ID,
    REFUND_ID,
    assert_nothing_booked,
    capture_charge,
    deliver_reversal,
    fake_viva_for_refund,
    paid_viva_order,
    refund_rows,
    refunded_payment_answer,
    reversal_outcome,
)


@pytest.mark.django_db
class TestVivaReversalWebhook:
    def test_a_documented_full_refund_refunds_the_order(self, refunded_signals):
        order = paid_viva_order()

        with fake_viva_for_refund(refund_amount=40.0) as fake:
            response = deliver_reversal()

        assert response.status_code == 200
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        # Whether a refund also means the goods came back is the admin's
        # call: the status of the order is left alone.
        assert order.status == OrderStatus.PROCESSING
        [refund] = refund_rows(order)
        assert refund.provider_reference == REFUND_ID
        assert refund.provider == "viva_wallet"
        assert refund.amount == Money(Decimal(40), "EUR")
        assert refund.charge.provider_reference == PAYMENT_ID
        assert [r["amount"] for r in refunded_signals] == [
            Money(Decimal(40), "EUR")
        ]
        assert reversal_outcome() == VivaWebhookEvent.OUTCOME_PROCESSED
        # The refund is verified; what was captured is the ledger's to say.
        assert fake.retrieved == [REFUND_ID]
        row = OrderHistory.objects.filter(
            order=order, change_type="PAYMENT"
        ).latest("id")
        assert row.new_value["payment_status"] == PaymentStatus.REFUNDED
        assert row.new_value["refund_id"] == REFUND_ID

    def test_a_part_refund_is_partially_refunded_and_carries_its_amount(
        self, refunded_signals
    ):
        order = paid_viva_order()

        # The documented body says -1000 (it contradicts its own
        # OriginalAmount of -12); Retrieve Transaction says 10 euros, and
        # is the only one believed.
        with fake_viva_for_refund(refund_amount=10.0):
            response = deliver_reversal()

        assert response.status_code == 200
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
        [refund] = refund_rows(order)
        assert refund.amount == Money(Decimal(10), "EUR")
        assert [r["amount"] for r in refunded_signals] == [
            Money(Decimal(10), "EUR")
        ]
        assert reversal_outcome() == VivaWebhookEvent.OUTCOME_PROCESSED

    def test_refunds_that_add_up_to_the_captured_amount_refund_the_order(
        self, refunded_signals
    ):
        order = paid_viva_order()
        second_refund = "7c1fd5ab-5f4e-4b6c-a3a2-5d0e9f7b1c11"
        viva = FakeVivaApi(
            transactions={
                PAYMENT_ID: refunded_payment_answer(),
                REFUND_ID: (
                    200,
                    retrieve_refund(amount=10.0, order_code=ORDER_CODE),
                ),
                second_refund: (
                    200,
                    retrieve_refund(
                        amount=30.0, order_code=ORDER_CODE, type_id=4
                    ),
                ),
            }
        )

        with viva:
            deliver_reversal()
            order.refresh_from_db()
            assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
            deliver_reversal(refund_id=second_refund)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        assert [r.provider_reference for r in refund_rows(order)] == [
            REFUND_ID,
            second_refund,
        ]
        assert [r["amount"] for r in refunded_signals] == [
            Money(Decimal(10), "EUR"),
            Money(Decimal(30), "EUR"),
        ]

    def test_a_redelivered_event_is_applied_once(self, refunded_signals):
        order = paid_viva_order()

        with fake_viva_for_refund(refund_amount=10.0):
            deliver_reversal()
            response = deliver_reversal()

        assert response.status_code == 200
        assert refund_rows(order).count() == 1
        assert len(refunded_signals) == 1
        assert (
            VivaWebhookEvent.objects.filter(
                transaction_id=REFUND_ID, event_type_id=1797
            ).count()
            == 1
        )

    def test_the_ledger_absorbs_a_delivery_the_event_log_did_not_stop(
        self, refunded_signals
    ):
        """``VivaWebhookEvent`` is the first guard; the ledger's unique
        ``(provider, provider_reference, kind)`` is the one that holds when
        a delivery gets past it (a parallel request, a wiped event log)."""
        order = paid_viva_order()
        data = reversal_created_event(
            refund_id=REFUND_ID, parent_id=PAYMENT_ID, order_code=ORDER_CODE
        )["EventData"]

        with fake_viva_for_refund(refund_amount=10.0):
            first = _handle_reversal_created(order, data, REFUND_ID)
            order.refresh_from_db()
            second = _handle_reversal_created(order, data, REFUND_ID)

        assert first is None  # booked
        assert second == VivaWebhookEvent.OUTCOME_SKIPPED
        assert refund_rows(order).count() == 1
        assert len(refunded_signals) == 1
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED

    def test_the_refund_the_app_made_is_not_applied_again_by_its_event(
        self, refunded_signals
    ):
        """Viva notifies EVERY refund, including the one ``cancel_order``
        just asked it for; booking that event too would refund the order
        twice (two history rows, two Meta events)."""
        order = paid_viva_order()
        in_app_refund = CANCEL_SUCCESS["TransactionId"]
        viva = FakeVivaApi(
            captured=CAPTURED,
            transactions={
                in_app_refund: (
                    200,
                    retrieve_refund(amount=CAPTURED, order_code=ORDER_CODE),
                ),
            },
        )

        with viva:
            OrderLifecycleService.cancel_order(order, reason="changed mind")
            assert len(refunded_signals) == 1
            deliver_reversal(refund_id=in_app_refund)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        assert [r.provider_reference for r in refund_rows(order)] == [
            in_app_refund
        ]
        assert len(refunded_signals) == 1
        assert (
            reversal_outcome(in_app_refund) == VivaWebhookEvent.OUTCOME_SKIPPED
        )

    def test_a_part_refund_the_app_made_is_not_counted_twice(
        self, refunded_signals
    ):
        """The order is only PARTIALLY_REFUNDED after it, so nothing but
        the refund id tells the event that follows from one already
        booked: counting it again would add the EUR 10 up to EUR 20."""
        order = paid_viva_order()
        in_app_refund = CANCEL_SUCCESS["TransactionId"]
        viva = FakeVivaApi(
            captured=CAPTURED,
            transactions={
                in_app_refund: (
                    200,
                    retrieve_refund(amount=10.0, order_code=ORDER_CODE),
                ),
            },
        )

        with viva:
            RefundService.refund_order(
                order, amount=Money(Decimal("10.00"), "EUR")
            )
            deliver_reversal(refund_id=in_app_refund)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
        assert [r.amount.amount for r in refund_rows(order)] == [
            Decimal("10.00")
        ]
        assert len(refunded_signals) == 1
        assert (
            reversal_outcome(in_app_refund) == VivaWebhookEvent.OUTCOME_SKIPPED
        )

    def test_reversal_skipped_when_transaction_not_refunded(
        self, refunded_signals
    ):
        """A spoofed 1797 quoting the id of a payment that was never
        refunded (Viva's documented Retrieve example: ``F``, type 5, a
        positive amount) is not honoured."""
        order = paid_viva_order()

        # ``refund_amount`` is what was paid back, so a payment's positive
        # 21.10 is a refund of -21.10.
        with fake_viva_for_refund(refund_amount=-21.1, transactionTypeId=5):
            response = deliver_reversal()

        assert response.status_code == 200
        assert_nothing_booked(order, refunded_signals, PaymentStatus.COMPLETED)
        assert reversal_outcome() == VivaWebhookEvent.OUTCOME_SKIPPED

    @pytest.mark.parametrize(
        "retrieved",
        [
            pytest.param({"statusId": "E"}, id="a-refund-that-failed"),
            pytest.param({"refund_amount": -10.0}, id="a-positive-amount"),
            pytest.param(
                {"orderCode": 1234567890123456}, id="another-orders-refund"
            ),
        ],
    )
    def test_reversal_skipped_for_anything_but_a_refund_of_this_order(
        self, refunded_signals, retrieved
    ):
        order = paid_viva_order()

        with fake_viva_for_refund(**retrieved):
            response = deliver_reversal()

        assert response.status_code == 200
        assert_nothing_booked(order, refunded_signals, PaymentStatus.COMPLETED)
        assert reversal_outcome() == VivaWebhookEvent.OUTCOME_SKIPPED

    def test_reversal_skipped_when_it_reverses_another_payment(
        self, refunded_signals
    ):
        order = paid_viva_order()

        with fake_viva_for_refund():
            response = deliver_reversal(
                parent_id="0f5d3a52-7a2b-4e1c-9a53-2b7c8e0d4f66"
            )

        assert response.status_code == 200
        assert_nothing_booked(order, refunded_signals, PaymentStatus.COMPLETED)
        # A parent that is none of the order's payments records nothing:
        # Viva's own event for this refund is still applied.
        assert not VivaWebhookEvent.objects.exists()

    def test_a_refund_is_attached_to_the_payment_its_parent_names(
        self, refunded_signals
    ):
        """An order paid twice (two of its checkout codes) holds two
        charges; the refund reverses the one ``ParentId`` names."""
        order = paid_viva_order()
        second_payment = "5d1f7b84-0b51-4d31-8f0e-6c9a3d2e7a10"
        capture_charge(order, second_payment, amount=25)

        with FakeVivaApi(
            transactions={
                REFUND_ID: (
                    200,
                    retrieve_refund(amount=25.0, order_code=ORDER_CODE),
                ),
            }
        ):
            deliver_reversal(parent_id=second_payment)

        [refund] = refund_rows(order)
        assert refund.charge.provider_reference == second_payment
        order.refresh_from_db()
        # 25 of the 65 captured across both payments is back.
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED

    def test_a_payment_the_ledger_never_recorded_is_read_from_viva(
        self, refunded_signals
    ):
        """The order's own ``payment_id`` is trusted (the event's
        ``ParentId`` must equal it); the capture is read from Viva once and
        recorded, and the refund is booked against it."""
        order = paid_viva_order(ledger=False)

        with fake_viva_for_refund(refund_amount=10.0) as fake:
            deliver_reversal()

        assert fake.retrieved == [REFUND_ID, PAYMENT_ID]
        [charge] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        )
        assert charge.provider_reference == PAYMENT_ID
        assert charge.amount == Money(Decimal(str(CAPTURED)), "EUR")
        [refund] = refund_rows(order)
        assert refund.charge == charge
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED

    def test_a_refund_before_its_payment_was_booked_books_that_payment(
        self, refunded_signals
    ):
        """A refund whose payment no webhook booked yet (its 1796 is late,
        lost, or verified and waiting for the order's lock) is not dropped:
        Viva says the payment is this order's, so it is booked first and
        the refund against it. The order, never confirmed and now holding
        nothing, is canceled and its stock released. The payment's own
        event, arriving after, neither revives nor ships it."""
        order = paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )

        with fake_viva_for_refund(refund_amount=CAPTURED) as fake:
            response = deliver_reversal()

        assert response.status_code == 200
        assert fake.retrieved == [REFUND_ID, PAYMENT_ID]
        [refund] = refund_rows(order)
        assert refund.charge.provider_reference == PAYMENT_ID
        assert refund.charge.amount == Money(Decimal(str(CAPTURED)), "EUR")
        assert reversal_outcome() == VivaWebhookEvent.OUTCOME_PROCESSED
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        assert order.status == OrderStatus.CANCELED

        with patch(
            "shipping.services.ShippingService.dispatch_create_shipment_task"
        ) as dispatch:
            handle_payment_created(
                order,
                {"StatusId": "F"},
                PAYMENT_ID,
                verified=(
                    PaymentStatus.COMPLETED,
                    verified_payment(order, str(ORDER_CODE)),
                ),
                cart=locked_cart(order),
            )

        dispatch.assert_not_called()
        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED
        assert order.payment_status == PaymentStatus.REFUNDED

    def test_a_part_refund_before_its_payment_was_booked_is_flagged(
        self, refunded_signals
    ):
        """What a part refund leaves held belongs to an order that was never
        confirmed: it is flagged for the store as a charge that does not
        match the order (``flag_payment_mismatch``: the flag, a history
        note and the staff email), never left PENDING unnoticed."""
        order = paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )

        with (
            fake_viva_for_refund(refund_amount=10.0),
            patch("emails.send.send_email") as sent,
        ):
            deliver_reversal()

        order.refresh_from_db()
        assert order.status == OrderStatus.PENDING
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
        flag = order.metadata[AMOUNT_MISMATCH_FLAG]
        assert flag["transaction_id"] == PAYMENT_ID
        assert flag["verified_amount"] == str(
            Money(Decimal(str(CAPTURED - 10.0)), "EUR")
        )
        assert "ops.payment_mismatch" in [
            c.args[0] for c in sent.call_args_list
        ]
        assert payment_hold.awaits_payment_review(order)

    def test_a_parent_in_other_letter_case_is_one_charge(
        self, refunded_signals
    ):
        """``ParentId`` comes from the unauthenticated body: a payment it
        names in other letters is the same Viva payment, and the 1796 that
        follows books no second CHARGE for it."""
        order = paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        viva = fake_viva_for_refund(refund_amount=10.0)
        viva.transactions[PAYMENT_ID.upper()] = refunded_payment_answer()

        with viva, patch("emails.send.send_email"):
            deliver_reversal(parent_id=PAYMENT_ID.upper())
            order.refresh_from_db()
            handle_payment_created(
                order,
                {"StatusId": "F"},
                PAYMENT_ID,
                verified=(
                    PaymentStatus.COMPLETED,
                    verified_payment(order, str(ORDER_CODE)),
                ),
                cart=locked_cart(order),
            )

        assert (
            order.payment_transactions.filter(
                kind=PaymentTransactionKind.CHARGE
            ).count()
            == 1
        )

    def test_a_parent_that_is_itself_a_refund_books_nothing(
        self, refunded_signals
    ):
        """A ``ParentId`` naming another refund of the order (a negative
        amount) is no payment: the event is skipped, never a 500 from the
        ledger's positive-amount constraint."""
        order = paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        other_refund = "7b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
        viva = fake_viva_for_refund(refund_amount=10.0)
        viva.transactions[other_refund] = (
            200,
            retrieve_refund(amount=5.0, order_code=ORDER_CODE),
        )

        with viva:
            response = deliver_reversal(parent_id=other_refund)

        assert response.status_code == 200
        assert not order.payment_transactions.exists()
        assert not VivaWebhookEvent.objects.exists()
