"""Viva webhook reversal (1797) handling, part two (G0275, #135): what is
read from Viva before the order row is locked, held charges, and retries.

Part one: ``test_viva_reversal_webhook.py``.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from djmoney.money import Money

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import AMOUNT_MISMATCH_FLAG, Order
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments import payment_hold
from order.payments.viva_provider import VivaWalletPaymentProvider
from order.payments.viva_settlement import handle_payment_created
from order.webhooks.viva.endpoint import _process_event_in_tenant
from order.webhooks.viva.reversals import _handle_reversal_created
from tests.utils.settlement import locked_cart
from tests.utils.viva import (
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
    deliver_reversal,
    fake_viva_for_refund,
    paid_viva_order,
    refund_rows,
    refunded_payment_answer,
    reversal_outcome,
)


@pytest.mark.django_db
class TestVivaReversalWebhookReads:
    @pytest.mark.parametrize("event_type_id", [1796, 1797, 1798, 1799])
    def test_viva_is_read_before_the_order_row_is_locked(
        self, event_type_id, refunded_signals
    ):
        """Every request an event sends to Viva (the refund and the payment
        it reverses, for a 1797) is sent before the order row is locked:
        a slow Viva never holds the row. Counted on the HTTP boundary, so a
        call by any path is seen."""
        paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        body = reversal_created_event(
            refund_id=REFUND_ID, parent_id=PAYMENT_ID, order_code=ORDER_CODE
        )["EventData"]
        sent_at_lock: list[int] = []
        lock = Order.objects.select_for_update
        viva = fake_viva_for_refund(refund_amount=10.0)

        def _lock(*args, **kwargs):
            sent_at_lock.append(len(viva.sent))
            return lock(*args, **kwargs)

        with (
            viva,
            patch.object(Order.objects, "select_for_update", _lock),
            patch("emails.send.send_email"),
        ):
            _process_event_in_tenant(
                order_code=str(ORDER_CODE),
                event_type_id=event_type_id,
                event_data={**body, "StatusId": "F"},
                transaction_id=REFUND_ID,
                status_id="F",
                txn_hash="deadbeef",
            )

        assert sent_at_lock
        assert sent_at_lock[0] > 0
        assert len(viva.sent) == sent_at_lock[0]
        if event_type_id == 1797:
            assert viva.retrieved == [REFUND_ID, PAYMENT_ID]
            assert refund_rows(
                Order.objects.get()
            ).get().charge.provider_reference == (PAYMENT_ID)

    def test_a_null_status_is_read_before_the_order_row_is_locked(
        self, refunded_signals
    ):
        """A 1796 whose ``StatusId`` is JSON ``null`` names no status, as
        an absent one: it is read before the lock like one that says ``F``,
        never from under the lock."""
        paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        body = reversal_created_event(
            refund_id=REFUND_ID, parent_id=PAYMENT_ID, order_code=ORDER_CODE
        )["EventData"]
        sent_at_lock: list[int] = []
        lock = Order.objects.select_for_update
        viva = fake_viva_for_refund(refund_amount=10.0)

        def _lock(*args, **kwargs):
            sent_at_lock.append(len(viva.sent))
            return lock(*args, **kwargs)

        with (
            viva,
            patch.object(Order.objects, "select_for_update", _lock),
            patch("emails.send.send_email"),
        ):
            _process_event_in_tenant(
                order_code=str(ORDER_CODE),
                event_type_id=1796,
                event_data={**body, "StatusId": None},
                transaction_id=REFUND_ID,
                status_id="",
                txn_hash="deadbeef",
            )

        assert sent_at_lock
        assert sent_at_lock[0] > 0
        assert len(viva.sent) == sent_at_lock[0]

    def test_a_parent_is_not_read_for_a_refund_of_another_order(
        self, refunded_signals
    ):
        """The ``ParentId`` of the unauthenticated body is read from Viva
        only once the refund itself is one of this order's: another
        order's transaction gets one Retrieve and is skipped."""
        paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        viva = fake_viva_for_refund()
        viva.transactions[REFUND_ID] = (
            200,
            retrieve_refund(amount=10.0, order_code=9999999999999999),
        )

        with viva:
            response = deliver_reversal()

        assert response.status_code == 200
        assert viva.retrieved == [REFUND_ID]
        assert reversal_outcome() == VivaWebhookEvent.OUTCOME_SKIPPED

    @pytest.mark.parametrize(
        ("parent_id", "answer"),
        [
            ("../orders?x=1", None),
            ("not-a-transaction", None),
            (
                "0f5d3a52-7a2b-4e1c-9a53-2b7c8e0d4f66",
                (404, ["Transaction Id does not exist."]),
            ),
        ],
        ids=["path", "not-a-guid", "unknown-to-viva"],
    )
    def test_a_forged_parent_is_skipped_never_a_500(
        self, parent_id, answer, refunded_signals
    ):
        """A ``ParentId`` that is no Viva transaction id is never sent to
        Viva, and one Viva does not know is a payment of nobody's: the
        event is skipped, not answered 500 for Viva to retry."""
        paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        viva = fake_viva_for_refund()
        if answer is not None:
            viva.transactions[parent_id] = answer

        with viva:
            response = deliver_reversal(parent_id=parent_id)

        assert response.status_code == 200
        expected = [REFUND_ID] if answer is None else [REFUND_ID, parent_id]
        assert viva.retrieved == expected
        # Nothing is recorded: Viva's own event for this refund, naming its
        # real parent, is still applied.
        assert not VivaWebhookEvent.objects.filter(
            transaction_id=REFUND_ID
        ).exists()
        with fake_viva_for_refund(), patch("emails.send.send_email"):
            deliver_reversal()
        assert refund_rows(Order.objects.get()).exists()

    def test_a_transaction_id_is_one_segment_of_the_retrieve_url(self):
        """A ``ParentId`` from the body is sent to Viva as one path segment:
        whatever it holds cannot reach another Viva endpoint with the
        store's token."""

        with FakeVivaApi() as viva:
            VivaWalletPaymentProvider().get_payment_status("x/../orders?y=1")

        [retrieve] = [r for r in viva.sent if r.method == "GET"]
        assert retrieve.path_url == (
            "/checkout/v2/transactions/x%2F..%2Forders%3Fy%3D1"
        )

    def test_a_full_refund_of_a_charge_held_for_review_is_left_to_staff(
        self, refunded_signals
    ):
        """A charge that did not match the order is flagged and waits for
        the store. The store refunds it in full at Viva: the refund is
        booked, and the order stays on the review worklist for staff to
        close; an order awaiting review is never canceled automatically."""
        order = paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        owed = order.calculate_order_total_amount().amount
        with patch("emails.send.send_email"):
            handle_payment_created(
                order,
                {"StatusId": "F"},
                PAYMENT_ID,
                verified=(
                    PaymentStatus.COMPLETED,
                    verified_payment(
                        order, str(ORDER_CODE), amount=float(owed) + 10
                    ),
                ),
                cart=locked_cart(order),
            )
            with fake_viva_for_refund(refund_amount=CAPTURED):
                deliver_reversal()

        order.refresh_from_db()
        assert refund_rows(order).exists()
        # Nobody paid it: it still waits for what it costs.
        assert order.status == OrderStatus.PENDING
        assert order.payment_status == PaymentStatus.PENDING
        assert payment_hold.awaits_payment_review(order)

    def test_a_part_refund_of_a_charge_held_for_review_keeps_its_flag(
        self, refunded_signals
    ):
        """A charge for the wrong amount is flagged by its 1796 and never
        booked. The store refunds its excess at Viva: the order stays on the
        review worklist with the flag it had, and staff are not emailed
        about the same payment a second time."""
        order = paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        owed = order.calculate_order_total_amount().amount

        with patch("emails.send.send_email") as sent:
            handle_payment_created(
                order,
                {"StatusId": "F"},
                PAYMENT_ID,
                verified=(
                    PaymentStatus.COMPLETED,
                    verified_payment(
                        order, str(ORDER_CODE), amount=float(owed) + 10
                    ),
                ),
                cart=locked_cart(order),
            )
            order.refresh_from_db()
            flag = order.metadata[AMOUNT_MISMATCH_FLAG]

            with fake_viva_for_refund(refund_amount=10.0):
                deliver_reversal()

        order.refresh_from_db()
        assert order.status == OrderStatus.PENDING
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
        assert order.metadata[AMOUNT_MISMATCH_FLAG] == flag
        assert [c.args[0] for c in sent.call_args_list].count(
            "ops.payment_mismatch"
        ) == 1
        assert payment_hold.awaits_payment_review(order)

    def test_a_full_refund_leaves_an_order_flagged_for_another_payment(
        self, refunded_signals
    ):
        """Paid twice: payment A for the wrong amount is flagged and never
        booked, payment B's own event is lost. The store refunds B in full:
        the ledger holds nothing, yet A is still at Viva, so the order is not
        canceled and stays on the review worklist for A."""
        order = paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        owed = order.calculate_order_total_amount().amount
        second = "5d1f7b84-0b51-4d31-8f0e-6c9a3d2e7a10"
        with patch("emails.send.send_email"):
            handle_payment_created(
                order,
                {"StatusId": "F"},
                PAYMENT_ID,
                verified=(
                    PaymentStatus.COMPLETED,
                    verified_payment(
                        order, str(ORDER_CODE), amount=float(owed) + 10
                    ),
                ),
                cart=locked_cart(order),
            )
            viva = fake_viva_for_refund(refund_amount=CAPTURED)
            viva.transactions[second] = refunded_payment_answer()

            with viva:
                deliver_reversal(parent_id=second)

        order.refresh_from_db()
        assert order.status == OrderStatus.PENDING
        assert order.metadata[AMOUNT_MISMATCH_FLAG]["transaction_id"] == (
            PAYMENT_ID
        )
        assert payment_hold.awaits_payment_review(order)

    def test_a_full_card_refund_of_an_order_also_paid_by_gift_card_cancels_it(
        self, refunded_signals
    ):
        """Paid partly with a gift card, the order is PARTIALLY_REFUNDED once
        its whole card payment is refunded, yet the store holds none of the
        customer's money: it is canceled, and the cancel gives the gift card
        back."""

        order = paid_viva_order(
            ledger=False,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            gift_card_amount=Money(Decimal(5), "EUR"),
            loyalty_discount=Money(Decimal(3), "EUR"),
        )
        GiftCardTransaction.objects.create(
            gift_card=GiftCardFactory(initial_value=Money(Decimal(5), "EUR")),
            kind=GiftCardTransactionKind.REDEEM,
            amount=Decimal(-5),
            order=order,
        )
        PointsTransaction.objects.create(
            user=order.user,
            points=-300,
            transaction_type=TransactionType.REDEEM,
            reference_order=order,
        )

        with (
            fake_viva_for_refund(refund_amount=CAPTURED),
            patch("emails.send.send_email"),
        ):
            deliver_reversal()

        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED
        assert GiftCardTransaction.objects.filter(
            order=order, kind=GiftCardTransactionKind.REFUND_CREDIT
        ).exists()
        assert PointsTransaction.objects.filter(
            reference_order=order,
            transaction_type=TransactionType.ADJUST,
            points__gt=0,
        ).exists()

    def test_reversal_skipped_when_its_parent_is_another_orders_payment(
        self, refunded_signals
    ):
        """The parent the ledger does not hold is booked only when Viva
        says it was paid on one of this order's codes."""
        order = paid_viva_order(ledger=False, payment_id="")
        viva = fake_viva_for_refund()
        viva.transactions[PAYMENT_ID] = refunded_payment_answer(
            orderCode=9999999999999999
        )

        with viva:
            response = deliver_reversal()

        assert response.status_code == 200
        assert_nothing_booked(order, refunded_signals, PaymentStatus.COMPLETED)
        assert not order.payment_transactions.exists()
        # A parent that is none of the order's payments records nothing:
        # Viva's own event for this refund is still applied.
        assert not VivaWebhookEvent.objects.exists()

    def test_reversal_skipped_when_no_transaction_id(self, refunded_signals):
        order = paid_viva_order()

        with FakeVivaApi() as fake:
            outcome = _handle_reversal_created(order, {}, "")

        assert outcome == VivaWebhookEvent.OUTCOME_SKIPPED
        assert fake.retrieved == []
        assert_nothing_booked(order, refunded_signals, PaymentStatus.COMPLETED)

    def test_reversal_is_retried_when_verification_is_unavailable(
        self, refunded_signals
    ):
        """A forged/unknown transaction id (Viva answers 404) must answer
        500 so Viva retries and the tenant loop moves on — never a
        silent state flip, and no audit row to dedup the retry."""
        order = paid_viva_order()

        with FakeVivaApi(retrieve=(404, ["Transaction Id does not exist."])):
            response = deliver_reversal(refund_id="forged-txn")

        assert response.status_code == 500
        assert not VivaWebhookEvent.objects.exists()
        assert_nothing_booked(order, refunded_signals, PaymentStatus.COMPLETED)

    def test_reversal_is_retried_when_the_capture_cannot_be_recorded(
        self, refunded_signals
    ):
        """For an order the ledger holds no payment of, a refund cannot be
        attached to one without what Viva captured, so the event is retried
        rather than guessed at."""
        order = paid_viva_order(ledger=False)
        viva = FakeVivaApi(
            transactions={
                PAYMENT_ID: (404, ["Transaction Id does not exist."]),
                REFUND_ID: (
                    200,
                    retrieve_refund(amount=10.0, order_code=ORDER_CODE),
                ),
            }
        )

        with viva:
            response = deliver_reversal()

        assert response.status_code == 500
        assert not VivaWebhookEvent.objects.exists()
        assert_nothing_booked(order, refunded_signals, PaymentStatus.COMPLETED)
