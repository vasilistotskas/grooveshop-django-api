"""A Stripe refund that was accepted and later FAILED.

Stripe books a refund as ``succeeded`` or ``pending`` and can move it to
``failed`` afterwards, returning the money to the merchant's Stripe balance
(docs.stripe.com/refunds). The ledger counted it when it was accepted, so a
``REFUND_REVERSAL`` row puts the money back as held, ``payment_status`` is
derived again, and staff are told.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from djmoney.money import Money
from djstripe.models import Event

from emails.registry import registry
from emails.render import render
from emails.types import Recipient, RenderEnv
from loyalty.enum import TransactionType
from loyalty.models import PointsTransaction, ReferralReward
from loyalty.tasks import reverse_order_points
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.enum.withdrawal import (
    OrderWithdrawalRefundedBy,
    OrderWithdrawalStatus,
)
from order.factories import (
    OrderFactory,
    OrderItemFactory,
    PaymentTransactionFactory,
)
from order.models import Order, OrderItem
from order.models.history import OrderHistory
from order.payments.payment_ledger import PaymentLedger
from order.refunds.service import RefundService
from order.tasks.periodic import complete_paid_delivered_orders
from order.webhooks.stripe.refunds import (
    handle_stripe_refund_failed,
    handle_stripe_refund_made,
)
from order.withdrawals.service import WithdrawalService
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from tests.utils.referrals import invited, referrals_on, shopper
from tests.utils.store_settings import switch_store_settings
from tests.utils.stripe_refunds import (
    CURRENT_REFUND_STATUS,
    FakeStripeRefunds,
    refund_event,
)
from tests.utils.withdrawals import stripe_withdrawal_order

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("refund_states"),
]

REVERSAL = PaymentTransactionKind.REFUND_REVERSAL


def _eur(amount: str) -> Money:
    return Money(Decimal(amount), "EUR")


def _order(captured="100.00"):
    order = OrderFactory(
        num_order_items=0,
        pay_way=PayWayFactory.create_online_payment(),
        payment_id="pi_failed",
        status=OrderStatus.DELIVERED,
        payment_status=PaymentStatus.COMPLETED,
        amount_due=_eur(captured),
    )
    PaymentTransactionFactory(
        order=order, amount=_eur(captured), provider_reference="pi_failed"
    )
    return order


def _event(
    refund_id: str,
    amount: int,
    *,
    status: str = "failed",
    kind: str = "refund.failed",
    payment_intent: str = "pi_failed",
) -> Mock:
    CURRENT_REFUND_STATUS[refund_id] = status
    event = Mock(spec=Event)
    event.id = f"evt_{kind}_{refund_id}"
    event.type = kind
    event.data = {
        "object": {
            "id": refund_id,
            "object": "refund",
            "status": status,
            "amount": amount,
            "currency": "eur",
            "payment_intent": payment_intent,
            "failure_reason": "expired_or_canceled_card",
        }
    }
    return event


def _deliver(event: Mock) -> None:
    handle_stripe_refund_failed(sender=None, event=event)


@pytest.fixture
def alerts():
    with patch("order.webhooks.stripe.refunds.send") as send_module:
        yield send_module.send_email


def _status(order) -> str:
    order.refresh_from_db()
    return order.payment_status


def _notes(order) -> list[str]:
    return [
        row.new_value["note"]
        for row in OrderHistory.objects.filter(order=order, change_type="NOTE")
    ]


class TestAFailedRefundIsReversed:
    def test_a_fully_refunded_order_is_back_to_paid(self, alerts):
        order = _order()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)
        assert _status(order) == PaymentStatus.REFUNDED
        [re_1] = [c for c in stripe_api.created]

        _deliver(_event(re_1.id, 10000))

        assert _status(order) == PaymentStatus.COMPLETED
        assert PaymentLedger.refunded(order) == 0
        assert PaymentLedger.refundable(order) == Decimal("100.00")
        [row] = order.payment_transactions.filter(kind=REVERSAL)
        assert row.provider_reference == re_1.id
        assert row.amount == _eur("100.00")

    def test_one_of_two_refunds_failing_leaves_the_other_standing(self, alerts):
        order = _order()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=_eur("30.00"))
            RefundService.refund_order(order, amount=_eur("20.00"))
        second = stripe_api.created[1]

        _deliver(_event(second.id, 2000))

        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
        assert PaymentLedger.refunded(order) == Decimal("30.00")
        assert PaymentLedger.refundable(order) == Decimal("70.00")

    def test_staff_are_told_on_the_order_and_by_email(self, alerts):
        order = _order()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)

        _deliver(_event(stripe_api.created[0].id, 10000))

        [note] = [n for n in _notes(order) if "FAILED" in n]
        assert "expired_or_canceled_card" in note
        assert "pay them back another way" in note
        alerts.assert_called_once()
        assert alerts.call_args.args[0] == "ops.refund_failed"
        alert = alerts.call_args.args[1]
        assert alert.order_id == order.id
        assert alert.provider == "Stripe"

    def test_a_dashboard_refund_booked_from_its_event_is_reversed(self, alerts):
        """The refund event books the row under the refund id, so the
        failure finds it by that same id."""
        order = _order()
        handle_stripe_refund_made(
            sender=None, event=refund_event("re_dashboard", "pi_failed", 4000)
        )
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED

        _deliver(_event("re_dashboard", 4000))

        assert _status(order) == PaymentStatus.COMPLETED
        assert PaymentLedger.refundable(order) == Decimal("100.00")
        [row] = order.payment_transactions.filter(kind=REVERSAL)
        assert row.provider_reference == "re_dashboard"


class TestOnlyAFailureCounts:
    def test_a_refund_that_succeeded_changes_nothing(self, alerts):
        order = _order()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)

        _deliver(
            _event(
                stripe_api.created[0].id,
                10000,
                status="succeeded",
                kind="refund.updated",
            )
        )

        assert _status(order) == PaymentStatus.REFUNDED
        assert not order.payment_transactions.filter(kind=REVERSAL).exists()
        alerts.assert_not_called()

    def test_the_three_events_and_a_redelivery_reverse_it_once(self, alerts):
        order = _order()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=_eur("60.00"))
        refund_id = stripe_api.created[0].id

        for kind in (
            "refund.failed",
            "refund.updated",
            "charge.refund.updated",
            "refund.failed",
        ):
            _deliver(_event(refund_id, 6000, kind=kind))

        assert order.payment_transactions.filter(kind=REVERSAL).count() == 1
        assert PaymentLedger.refunded(order) == 0
        alerts.assert_called_once()

    def test_a_refund_the_ledger_never_counted_is_ignored(self, alerts):
        order = _order()

        _deliver(_event("re_unknown", 5000))

        assert _status(order) == PaymentStatus.COMPLETED
        assert not order.payment_transactions.filter(kind=REVERSAL).exists()
        alerts.assert_not_called()

    def test_an_unknown_payment_is_ignored(self, alerts):
        _deliver(_event("re_x", 5000, payment_intent="pi_nobody"))

        alerts.assert_not_called()


class TestTheCurrentStateDecides:
    def test_a_failure_event_for_a_refund_stripe_now_reports_succeeded_is_ignored(
        self, alerts, refund_states
    ):
        order = _order()
        _refund_made("re_flip", 6000)
        event = _event("re_flip", 6000)
        refund_states["re_flip"] = "succeeded"

        _deliver(event)

        assert PaymentLedger.refunded(order) == Decimal("60.00")
        assert not order.payment_transactions.filter(kind=REVERSAL).exists()
        alerts.assert_not_called()

    def test_a_canceled_refund_is_reversed_like_a_failed_one(self, alerts):
        order = _order()
        _refund_made("re_cancel", 6000)

        _deliver(_event("re_cancel", 6000, status="canceled"))

        assert PaymentLedger.refunded(order) == 0


class TestTheLedgerKeepsAddingUpAfterAReversal:
    def test_a_failed_refund_can_be_refunded_again(self, alerts):
        order = _order()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)
            stripe_api.created[0].status = "failed"
            _deliver(_event(stripe_api.created[0].id, 10000))
            stripe_api.status = "succeeded"
            result = RefundService.refund_order(order)

        assert result.refunded == _eur("100.00")
        assert _status(order) == PaymentStatus.REFUNDED
        assert PaymentLedger.refunded(order) == Decimal("100.00")


def _refund_made(
    refund_id: str, cents: int, current: str | None = None
) -> None:
    handle_stripe_refund_made(
        sender=None,
        event=refund_event(refund_id, "pi_failed", cents, current=current),
    )


def _kinds(order) -> list[str]:
    return [
        row.kind
        for row in order.payment_transactions.exclude(
            kind=PaymentTransactionKind.CHARGE
        ).order_by("id")
    ]


class TestRefundEventsAroundAFailure:
    """Each refund is its own row under its own id, so a failure reverses
    exactly that refund and the events of the others change nothing."""

    def test_30_succeeds_20_pending_then_fails_then_events_replay(self, alerts):
        order = _order()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=_eur("30.00"))
            stripe_api.status = "pending"
            RefundService.refund_order(order, amount=_eur("20.00"))
        assert PaymentLedger.refunded(order) == Decimal("50.00")
        first, failed = stripe_api.created

        _deliver(_event(failed.id, 2000))
        _refund_made(first.id, 3000)
        _refund_made(failed.id, 2000, current="failed")

        assert PaymentLedger.refunded(order) == Decimal("30.00")
        assert _kinds(order) == [
            PaymentTransactionKind.REFUND,
            PaymentTransactionKind.REFUND,
            REVERSAL,
        ]
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
        assert PaymentLedger.refundable(order) == Decimal("70.00")

    def test_the_same_sequence_booked_from_dashboard_events(self, alerts):
        order = _order()
        _refund_made("re_30", 3000)
        _refund_made("re_failed", 2000)
        assert PaymentLedger.refunded(order) == Decimal("50.00")

        _deliver(_event("re_failed", 2000))
        _refund_made("re_failed", 2000, current="failed")

        assert PaymentLedger.refunded(order) == Decimal("30.00")
        assert _kinds(order) == [
            PaymentTransactionKind.REFUND,
            PaymentTransactionKind.REFUND,
            REVERSAL,
        ]

    def test_a_refund_after_the_failure_is_still_booked(self, alerts):
        order = _order()
        _refund_made("re_30", 3000)
        _refund_made("re_failed", 2000)
        _deliver(_event("re_failed", 2000))

        _refund_made("re_later", 4000)

        assert PaymentLedger.refunded(order) == Decimal("70.00")


class TestAWithdrawalStatementPaidByIt:
    def test_is_open_to_its_refund_again(self, alerts):
        # Its refund settled the statement; the card refused it later.
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        statement = WithdrawalService.submit(
            order,
            key=uuid4(),
            full_name="Maria Papadopoulou",
            lines=[(item.pk, 2)],
        )
        WithdrawalService.accept(statement)
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(
                order, lines=[(item, 2)], withdrawal=statement
            )
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED
        assert statement.refunded_by == OrderWithdrawalRefundedBy.REFUNDS
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 2000, payment_intent=order.payment_id))

        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.ACCEPTED
        assert statement.refunded_by == ""

    def test_paid_by_a_refund_for_no_statement_is_open_again(self, alerts):
        # A refund of the whole line, made for no statement, paid for it.
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        statement = self._accepted(order, item, 1)
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, lines=[(item, 2)])
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 2000, payment_intent=order.payment_id))

        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.ACCEPTED

    def test_one_that_cannot_be_valued_never_loses_the_failure(self, alerts):
        # Staff deleted a discounted line: what is left of the discount no
        # longer adds up, so no statement of the order can be compared.
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        self._accepted(order, item, 1)
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=Money("5.00", "EUR"))
        OrderItem.objects.filter(pk=item.pk).update(
            discount_allocation=Money("1.00", "EUR")
        )
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 500, payment_intent=order.payment_id))

        assert order.payment_transactions.filter(
            kind=PaymentTransactionKind.REFUND_REVERSAL
        ).exists()

    def test_marked_refunded_by_staff_stays_so(self, alerts):
        # Staff recorded money paid back elsewhere; a failed refund that
        # never paid for the statement leaves their word alone.
        order = stripe_withdrawal_order(3)
        item = order.items.get()
        statement = self._accepted(order, item, 1)
        WithdrawalService.mark_refunded(statement)
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, lines=[(item, 1)])
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 1000, payment_intent=order.payment_id))

        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED

    def test_marked_by_staff_stays_so_when_a_failed_refund_covered_it(
        self, alerts
    ):
        # A refund of the whole line, for no statement, settled after staff
        # marked the statement refunded, so it covered the statement too.
        # Its failure takes nothing from what staff confirmed.
        order = stripe_withdrawal_order(3)
        item = order.items.get()
        statement = self._accepted(order, item, 1)
        WithdrawalService.mark_refunded(statement)
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, lines=[(item, 3)])
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 3000, payment_intent=order.payment_id))

        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED
        assert statement.refunded_by == OrderWithdrawalRefundedBy.STAFF

    @staticmethod
    def _accepted(order, item, units):
        statement = WithdrawalService.submit(
            order,
            key=uuid4(),
            full_name="Maria Papadopoulou",
            lines=[(item.pk, units)],
        )
        WithdrawalService.accept(statement)
        return statement


class TestThePointsItWithheld:
    """An order that completed after part of it went back earned nothing
    (``loyalty.services.reversal_due``). The refund failed: it was paid
    whole."""

    @pytest.fixture
    def referral(self):
        referrals_on()
        return invited(shopper("friend@example.com"), shopper("r@example.com"))

    @pytest.fixture
    def order(self, referral):
        """The invited friend's first order, delivered."""
        order = _order()
        OrderItemFactory(
            order=order, product=ProductFactory(points=100), quantity=1
        )
        Order.objects.filter(pk=order.pk).update(
            user=referral.friend,
            email=referral.friend.email,
            payment_method="stripe",
        )
        order.refresh_from_db()
        return order

    @staticmethod
    def _given(order) -> list[tuple[str, bool]]:
        """What the buyer got: of the order, and for being invited."""
        return [
            (row.transaction_type, row.reference_order_id == order.pk)
            for row in PointsTransaction.objects.filter(
                user=order.user
            ).order_by("pk")
        ]

    BOTH = [(TransactionType.EARN, True), (TransactionType.BONUS, False)]

    def _refunded(self, order, *amounts: str) -> list[str]:
        with FakeStripeRefunds() as stripe_api:
            for amount in amounts:
                RefundService.refund_order(order, amount=_eur(amount))
        return [refund.id for refund in stripe_api.created]

    def test_are_given_once_the_refund_fails(self, alerts, order):
        [failed] = self._refunded(order, "30.00")
        assert complete_paid_delivered_orders()["advanced"] == 1
        assert self._given(order) == []

        _deliver(_event(failed, 3000))
        _deliver(_event(failed, 3000, kind="refund.updated"))

        assert _status(order) == PaymentStatus.COMPLETED
        assert self._given(order) == self.BOTH

    def test_not_while_another_part_is_back(self, alerts, order):
        [failed, _made] = self._refunded(order, "30.00", "20.00")
        complete_paid_delivered_orders()

        _deliver(_event(failed, 3000))

        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
        assert self._given(order) == []

    def test_the_older_reversal_takes_nothing_after_the_award(
        self, alerts, order
    ):
        """All of it was refunded in two steps, which queued the reversal.
        Both refunds fail, and the award runs before it."""
        [part] = self._refunded(order, "30.00")
        complete_paid_delivered_orders()
        with patch(
            "loyalty.signals.loyalty_tasks.reverse_order_points"
        ) as queued:
            with FakeStripeRefunds(id_prefix="re_rest") as stripe_api:
                RefundService.refund_order(order, amount=_eur("70.00"))
            [rest] = [refund.id for refund in stripe_api.created]
        assert _status(order) == PaymentStatus.REFUNDED
        assert queued.mock_calls
        _deliver(_event(part, 3000))
        _deliver(_event(rest, 7000))
        assert self._given(order) == self.BOTH

        assert reverse_order_points(order.pk)["points_reversed"] == 0

        assert self._given(order) == self.BOTH
        assert ReferralReward.objects.get().taken_back_at is None

    def test_nor_again_when_the_order_had_earned_them(self, alerts, order):
        complete_paid_delivered_orders()
        assert self._given(order) == self.BOTH
        [failed] = self._refunded(order, "30.00")

        _deliver(_event(failed, 3000))

        assert self._given(order) == self.BOTH

    def test_an_order_not_completed_yet_earns_them_when_it_is(
        self, alerts, order
    ):
        [failed] = self._refunded(order, "30.00")
        _deliver(_event(failed, 3000))
        assert self._given(order) == []

        assert complete_paid_delivered_orders()["advanced"] == 1

        assert self._given(order) == self.BOTH


class TestPointsTakenBackNote:
    """When an earlier full refund already took back loyalty points or
    referral rewards, the failed-refund note and operational email list
    what was taken back from the ledger and where to grant them again by
    hand (Customers → Adjust loyalty points). Nothing is added when nothing
    was taken back."""

    @staticmethod
    def _customer_order(user, *, points: int = 100) -> Order:
        order = _order()
        OrderItemFactory(
            order=order,
            product=ProductFactory(
                points=points, points_coefficient=Decimal(0)
            ),
            quantity=1,
        )
        Order.objects.filter(pk=order.pk).update(
            user=user,
            email=user.email,
            payment_method="stripe",
        )
        order.refresh_from_db()
        return order

    @staticmethod
    def _failed_note(order: Order) -> str:
        [note] = [n for n in _notes(order) if "FAILED" in n]
        return note

    @staticmethod
    def _render_alert(alert, language: str):
        return render(
            registry.get("ops.refund_failed"),
            alert,
            RenderEnv(
                language=language,
                recipient=Recipient(
                    address="owner@store.test", language=language
                ),
            ),
        )

    def test_names_order_points_taken_back_in_note_and_email(self, alerts):
        switch_store_settings(LOYALTY_ENABLED=True)
        user = shopper("buyer@example.com")
        order = self._customer_order(user, points=100)
        complete_paid_delivered_orders()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 10000))

        expected_en = (
            "Loyalty points taken back for this order: 100 order points. "
            "They are not given again automatically; if the refund is not "
            "repeated, grant them again by hand under Customers → Adjust "
            "loyalty points."
        )
        expected_el = (
            "Πόντοι Loyalty που ανακλήθηκαν για αυτή την παραγγελία: "
            "100 πόντοι παραγγελίας. Δεν αποδίδονται ξανά αυτόματα· αν η "
            "επιστροφή χρημάτων δεν επαναληφθεί, αποδώστε τους ξανά "
            "χειροκίνητα από Πελάτες → Προσαρμογή πόντων Loyalty."
        )
        assert expected_en in self._failed_note(order)
        alert = alerts.call_args.args[1]
        rendered_en = self._render_alert(alert, "en")
        rendered_el = self._render_alert(alert, "el")
        assert expected_en in rendered_en.text
        assert expected_en in rendered_en.html
        assert expected_el in rendered_el.text
        assert expected_el in rendered_el.html

    def test_uses_clamped_ledger_amount_not_recalculation(self, alerts):
        switch_store_settings(
            LOYALTY_ENABLED=True,
            LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE=False,
        )
        user = shopper("clamped@example.com")
        order = self._customer_order(user, points=100)
        complete_paid_delivered_orders()
        PointsTransaction.objects.create(
            user=user,
            points=-60,
            transaction_type=TransactionType.REDEEM,
            description="Spent elsewhere",
        )
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 10000))

        note = self._failed_note(order)
        assert "40 order points" in note
        assert "100 order points" not in note

    def test_names_order_points_and_both_referral_rewards(self, alerts):
        referrals_on(referrer=50, friend=30)
        referral = invited(
            shopper("friend2@example.com"), shopper("ref2@example.com")
        )
        order = self._customer_order(referral.friend, points=100)
        complete_paid_delivered_orders()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 10000))

        expected_en = (
            "Loyalty points taken back for this order: 100 order points, "
            "30 referral points from the customer, 50 referral points from "
            "the referrer. They are not given again automatically; if the "
            "refund is not repeated, grant them again by hand under "
            "Customers → Adjust loyalty points."
        )
        expected_el = (
            "Πόντοι Loyalty που ανακλήθηκαν για αυτή την παραγγελία: "
            "100 πόντοι παραγγελίας, 30 πόντοι σύστασης από τον πελάτη, "
            "50 πόντοι σύστασης από τον πελάτη που έκανε τη σύσταση. Δεν "
            "αποδίδονται ξανά αυτόματα· αν η επιστροφή χρημάτων δεν "
            "επαναληφθεί, αποδώστε τους ξανά χειροκίνητα από Πελάτες → "
            "Προσαρμογή πόντων Loyalty."
        )
        assert expected_en in self._failed_note(order)
        alert = alerts.call_args.args[1]
        assert expected_en in self._render_alert(alert, "en").text
        assert expected_el in self._render_alert(alert, "el").text

    def test_names_only_the_referral_reward_actually_taken_back(self, alerts):
        referrals_on(referrer=50, friend=30)
        switch_store_settings(LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE=False)
        referral = invited(
            shopper("friend3@example.com"), shopper("ref3@example.com")
        )
        order = self._customer_order(referral.friend, points=100)
        complete_paid_delivered_orders()
        # Friend spends everything before the refund, so only the referrer's
        # 50 referral points can be taken back.
        PointsTransaction.objects.create(
            user=referral.friend,
            points=-130,
            transaction_type=TransactionType.REDEEM,
            description="Spent all",
        )
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 10000))

        expected_en = (
            "Loyalty points taken back for this order: 50 referral points "
            "from the referrer. They are not given again automatically; if "
            "the refund is not repeated, grant them again by hand under "
            "Customers → Adjust loyalty points."
        )
        note = self._failed_note(order)
        assert expected_en in note
        assert "order point" not in note
        assert "from the customer" not in note

    def test_partial_refund_reverses_nothing_so_note_stays_unchanged(
        self, alerts
    ):
        referrals_on(referrer=50, friend=30)
        referral = invited(
            shopper("friend4@example.com"), shopper("ref4@example.com")
        )
        order = self._customer_order(referral.friend, points=100)
        complete_paid_delivered_orders()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=_eur("30.00"))
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 3000))

        assert "Loyalty points taken back" not in self._failed_note(order)
        assert "Adjust loyalty points" not in self._failed_note(order)
        alert = alerts.call_args.args[1]
        assert (
            "Loyalty points taken back"
            not in self._render_alert(alert, "en").text
        )

    def test_two_partial_refunds_reaching_full_then_one_fails_notes_points(
        self, alerts
    ):
        switch_store_settings(LOYALTY_ENABLED=True)
        user = shopper("split@example.com")
        order = self._customer_order(user, points=100)
        complete_paid_delivered_orders()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=_eur("30.00"))
            RefundService.refund_order(order, amount=_eur("70.00"))
        second = stripe_api.created[1]

        _deliver(_event(second.id, 7000))

        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
        assert "100 order points" in self._failed_note(order)

    def test_singular_point_wording(self, alerts):
        switch_store_settings(LOYALTY_ENABLED=True)
        user = shopper("one@example.com")
        order = self._customer_order(user, points=1)
        complete_paid_delivered_orders()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 10000))

        assert "1 order point." in self._failed_note(order)
        alert = alerts.call_args.args[1]
        assert "1 πόντος παραγγελίας." in self._render_alert(alert, "el").text

    def test_guest_order_and_loyalty_off_leave_note_unchanged(self, alerts):
        switch_store_settings(LOYALTY_ENABLED=False)
        order = _order()
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)
        [refund] = stripe_api.created

        _deliver(_event(refund.id, 10000))

        assert "Loyalty points taken back" not in self._failed_note(order)
        alert = alerts.call_args.args[1]
        assert (
            "Loyalty points taken back"
            not in self._render_alert(alert, "en").text
        )
