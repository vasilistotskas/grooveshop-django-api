"""Refunds in the value of what came back (owner decision, 2026-10-18).

Staff enter the value the customer returned. The provider's money is paid
back first; anything beyond it goes back to what the order paid with gift
cards and points, in proportion to how much each gave. Refunding only the
provider's share therefore no longer hands back the whole gift-card
redemption: a EUR 90 gift card plus EUR 10 card order, a EUR 10 item
returned, gets EUR 10 back by card and nothing on the gift card.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.test import RequestFactory
from django.utils import timezone
from djmoney.money import Money

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from giftcard.services import GiftCardService
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from loyalty.services import LoyaltyService
from order.admin.forms import ReturnOrderForm
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.enum.withdrawal import OrderWithdrawalStatus
from order.exceptions import PaymentError, RefundOutstandingError
from order.factories import (
    OrderFactory,
    OrderItemFactory,
    PaymentTransactionFactory,
)
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.service import OrderLifecycleService
from order.models import CreditAllocation
from order.models.history import OrderHistory
from order.models.refund_attempt import RefundAttempt, RefundAttemptStatus
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import PaymentLedger
from order.payments.stored_value import StoredValue, StoredValues
from order.refunds.service import RefundService
from pay_way.factories import PayWayFactory
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.withdrawals import accepted_statement
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


def _eur(amount: str | int) -> Money:
    return Money(Decimal(str(amount)), "EUR")


def _order(
    *,
    card: str = "40.00",
    gift: str = "60.00",
    points_value: str = "0.00",
    points: int = 0,
    status: OrderStatus = OrderStatus.DELIVERED,
):
    """An order paid *card* by Stripe, *gift* by one gift card and
    *points_value* by *points* loyalty points."""

    user = UserAccountFactory(num_addresses=0)
    order = OrderFactory(
        user=user,
        num_order_items=0,
        # An order paid with no provider has neither a pay way nor a payment.
        pay_way=PayWayFactory.create_online_payment()
        if Decimal(card) > 0
        else None,
        status=status,
        payment_status=PaymentStatus.COMPLETED,
        payment_id="pi_value" if Decimal(card) > 0 else "",
        amount_due=_eur(card),
        gift_card_amount=_eur(gift),
        loyalty_discount=_eur(points_value),
    )
    if Decimal(card) > 0:
        PaymentTransactionFactory(
            order=order, amount=_eur(card), provider_reference="pi_value"
        )
    cards = []
    if Decimal(gift) > 0:
        gift_card = GiftCardFactory(initial_value=_eur(gift))
        GiftCardTransaction.objects.create(
            gift_card=gift_card,
            kind=GiftCardTransactionKind.REDEEM,
            amount=-Decimal(gift),
            order=order,
        )
        cards.append(gift_card)
    if points:
        PointsTransaction.objects.create(
            user=user,
            points=points,
            transaction_type=TransactionType.EARN,
        )
        PointsTransaction.objects.create(
            user=user,
            points=-points,
            transaction_type=TransactionType.REDEEM,
            reference_order=order,
        )
    return order, cards


def _attempt(order):
    """A refund attempt for the credit to name: each part of a refund is
    credited for its own."""

    return RefundAttempt.objects.create(
        order=order,
        charge=None,
        kind="STORED_VALUE",
        amount=Money(Decimal("1.00"), "EUR"),
    )


def _status(order) -> str:
    order.refresh_from_db()
    return order.payment_status


def _credited(order) -> Decimal:
    return sum(
        (
            row.amount
            for row in GiftCardTransaction.objects.filter(
                order=order, kind=GiftCardTransactionKind.REFUND_CREDIT
            )
        ),
        Decimal(0),
    )


def _restored(order) -> int:
    return sum(
        PointsTransaction.objects.filter(
            reference_order=order,
            transaction_type=TransactionType.ADJUST,
            points__gt=0,
        ).values_list("points", flat=True)
    )


class TestTheProviderIsRefundedFirst:
    def test_refunding_the_card_share_leaves_the_gift_card_alone(self):
        order, _cards = _order()

        with FakeStripeRefunds() as stripe_api:
            result = RefundService.refund_order(order, amount=_eur("40.00"))

        assert result.complete is True
        assert stripe_api.amounts == [4000]
        assert _credited(order) == 0
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
        assert PaymentLedger.refundable_value(order) == Decimal("60.00")

    def test_a_refund_below_the_card_share_is_all_card(self):
        order, _cards = _order()

        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=_eur("10.00"))

        assert stripe_api.amounts == [1000]
        assert _credited(order) == 0

    def test_the_whole_value_returns_card_and_gift_card_and_completes(
        self, refunded_signals
    ):
        order, [card] = _order()

        with FakeStripeRefunds() as stripe_api:
            result = RefundService.refund_order(order, amount=_eur("100.00"))

        assert result.complete is True
        assert result.refunded == _eur("40.00")
        assert result.stored == _eur("60.00")
        assert stripe_api.amounts == [4000]
        assert _credited(order) == Decimal("60.00")
        assert card.balance == _eur("60.00")
        assert _status(order) == PaymentStatus.REFUNDED
        assert PaymentLedger.refundable_value(order) == 0
        # One signal for the card refund, none for stored value (no money
        # moved through a provider).
        assert len(refunded_signals) == 1

    def test_nothing_named_returns_everything(self):
        order, _cards = _order()

        with FakeStripeRefunds() as stripe_api:
            result = RefundService.refund_order(order)

        assert result.refunded == _eur("40.00")
        assert result.stored == _eur("60.00")
        assert stripe_api.amounts == [4000]
        assert _credited(order) == Decimal("60.00")
        assert _status(order) == PaymentStatus.REFUNDED


class TestInParts:
    def test_the_excess_over_the_card_credits_the_gift_card_in_parts(self):
        order, [card] = _order()

        with FakeStripeRefunds() as stripe_api:
            first = RefundService.refund_order(order, amount=_eur("70.00"))
            assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
            second = RefundService.refund_order(order, amount=_eur("30.00"))

        assert first.refunded == _eur("40.00")
        assert first.stored == _eur("30.00")
        assert second.refunded == _eur("0.00")
        assert second.stored == _eur("30.00")
        assert stripe_api.amounts == [4000]
        assert _credited(order) == Decimal("60.00")
        assert card.balance == _eur("60.00")
        assert _status(order) == PaymentStatus.REFUNDED
        # Two credits on one card for one order: the ledger allows it.
        assert (
            GiftCardTransaction.objects.filter(
                order=order, kind=GiftCardTransactionKind.REFUND_CREDIT
            ).count()
            == 2
        )

    def test_each_credit_names_the_refund_that_made_it(self):
        order, _cards = _order()

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("70.00"))

        [credit] = GiftCardTransaction.objects.filter(
            order=order, kind=GiftCardTransactionKind.REFUND_CREDIT
        )
        attempt = credit.refund_attempt
        assert attempt is not None
        assert attempt.amount == _eur("30.00")
        assert attempt.status == RefundAttemptStatus.SETTLED

    def test_two_cards_are_credited_what_each_gave(self):
        order, [first] = _order(card="20.00", gift="30.00")
        second = GiftCardFactory(initial_value=_eur("50.00"))
        GiftCardTransaction.objects.create(
            gift_card=second,
            kind=GiftCardTransactionKind.REDEEM,
            amount=Decimal("-50.00"),
            order=order,
        )
        Order = type(order)
        Order.objects.filter(pk=order.pk).update(gift_card_amount=_eur("80.00"))
        order.refresh_from_db()

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("60.00"))

        # 20 card, then 40 of the 80 on cards, split by what is left on
        # each (30 : 50), to the cent: 15.00 and 25.00.
        assert first.balance == _eur("15.00")
        assert second.balance == _eur("25.00")


class TestWhatCannotBeRefunded:
    def test_more_than_the_card_and_the_stored_value_is_refused(self):
        order, _cards = _order()

        with FakeStripeRefunds() as stripe_api, pytest.raises(PaymentError):
            RefundService.refund_order(order, amount=_eur("100.01"))

        assert stripe_api.calls == []
        assert _credited(order) == 0

    def test_a_declined_card_refund_leaves_the_gift_card_alone(self):
        order, _cards = _order()

        with FakeStripeRefunds(status="failed"):
            result = RefundService.refund_order(order, amount=_eur("100.00"))

        assert result.complete is False
        assert result.stored == _eur("0.00")
        assert _credited(order) == 0
        assert {a.status for a in order.refund_attempts.all()} == {
            RefundAttemptStatus.DECLINED
        }
        assert PaymentLedger.refundable_value(order) == Decimal("100.00")

    def test_an_open_dispute_holds_the_stored_value_too(self):
        order, _cards = _order()
        order.metadata = {
            "disputed": True,
            "dispute_id": "dp_1",
            "dispute_status": "needs_response",
        }
        order.save(update_fields=["metadata"])

        with FakeStripeRefunds(), pytest.raises(PaymentError):
            RefundService.refund_order(order, amount=_eur("100.00"))

        assert _credited(order) == 0


class TestAnOrderPaidEntirelyWithGiftCards:
    def test_it_can_be_refunded_onto_the_card(self):
        order, [card] = _order(card="0.00", gift="25.00")

        result = RefundService.refund_order(order, amount=_eur("25.00"))

        assert result.complete is True
        assert result.refunded == _eur("0.00")
        assert result.stored == _eur("25.00")
        assert card.balance == _eur("25.00")
        assert _status(order) == PaymentStatus.REFUNDED

    def test_it_is_open_until_it_is_refunded(self):
        order, _cards = _order(card="0.00", gift="25.00")

        assert PaymentLedger.refund_open(order) is True
        RefundService.refund_order(order)
        assert PaymentLedger.refund_open(order) is False


class TestPointsGoBackInProportion:
    """EUR 40 card, EUR 40 gift card and EUR 20 of points (2000 points):
    the excess over the card splits 40 : 20 between card and points."""

    def _paid(self):
        return _order(
            card="40.00", gift="40.00", points_value="20.00", points=2000
        )

    def test_a_part_refund_returns_a_part_of_each(self):
        order, _cards = self._paid()

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("70.00"))

        # 40 to the card, 30 of the 60 stored: 20 on the gift card and 10
        # of the 20 of points, which is 1000 of the 2000.
        assert _credited(order) == Decimal("20.00")
        assert _restored(order) == 1000
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED

    def test_the_rest_returns_exactly_what_is_left(self):
        order, _cards = self._paid()

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("70.00"))
            RefundService.refund_order(order, amount=_eur("30.00"))

        assert _credited(order) == Decimal("40.00")
        assert _restored(order) == 2000
        assert _status(order) == PaymentStatus.REFUNDED

    def test_a_rounding_remainder_is_not_lost_on_the_last_refund(self):
        order, _cards = _order(
            card="10.00", gift="10.00", points_value="10.00", points=999
        )

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("11.00"))
            RefundService.refund_order(order, amount=_eur("11.00"))
            # The last refund asks for what is left (the dialog's default),
            # whatever rounding the parts before it left behind.
            RefundService.refund_order(order)

        assert _credited(order) == Decimal("10.00")
        assert _restored(order) == 999

    def test_the_points_come_back_with_a_balance_the_customer_can_spend(self):

        order, _cards = self._paid()
        user = order.user
        assert LoyaltyService.get_user_balance(user) == 0

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("100.00"))

        assert LoyaltyService.get_user_balance(user) == 2000


class TestARepeatIsNotASecondRefund:
    def test_a_stored_share_is_credited_once_when_asked_twice(self):
        order, _cards = _order(card="0.00", gift="25.00")
        RefundService.refund_order(order, amount=_eur("10.00"))

        RefundService.refund_order(order, amount=_eur("10.00"))

        assert _credited(order) == Decimal("20.00")
        with pytest.raises(PaymentError):
            RefundService.refund_order(order, amount=_eur("10.00"))
        assert _credited(order) == Decimal("20.00")

    def test_a_crash_before_the_credit_is_resumed_not_repeated(self):
        order, _cards = _order(card="0.00", gift="25.00")
        attempt = RefundAttempt.objects.create(
            order=order,
            charge=None,
            kind="STORED_VALUE",
            amount=_eur("25.00"),
        )

        result = RefundService.refund_order(order, amount=_eur("25.00"))

        assert result.stored == _eur("25.00")
        assert order.refund_attempts.count() == 1
        attempt.refresh_from_db()
        assert attempt.status == RefundAttemptStatus.SETTLED
        assert _credited(order) == Decimal("25.00")


class TestACancelAndARefundShareOneRedemption:
    def test_the_redemption_goes_back_once(self):
        order, [card] = _order(status=OrderStatus.PROCESSING)

        with FakeStripeRefunds():
            OrderCancellation.cancel_order(order, customer_initiated=False)

        assert _credited(order) == Decimal("60.00")
        assert card.balance == _eur("60.00")


class TestClosingAsRefunded:
    def test_it_waits_for_the_stored_value_too(self):

        order, _cards = _order(status=OrderStatus.RETURNED)
        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("40.00"))

        with pytest.raises(RefundOutstandingError):
            OrderLifecycleService.update_order_status(
                order, OrderStatus.REFUNDED
            )

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("60.00"))
        OrderLifecycleService.update_order_status(order, OrderStatus.REFUNDED)
        order.refresh_from_db()
        assert order.status == OrderStatus.REFUNDED


class TestTheLastReturnCompletesTheOrder:
    def _earned(self, order, points=50):
        PointsTransaction.objects.create(
            user=order.user,
            points=points,
            transaction_type=TransactionType.EARN,
            reference_order=order,
        )

    @staticmethod
    def _reversed(order) -> int:
        return -sum(
            PointsTransaction.objects.filter(
                reference_order=order,
                transaction_type=TransactionType.ADJUST,
                points__lt=0,
            ).values_list("points", flat=True)
        )

    def test_the_points_it_earned_come_off_with_the_last_part_only(self):
        order, _cards = _order(
            card="40.00", gift="40.00", points_value="20.00", points=2000
        )
        self._earned(order)

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("70.00"))
            assert self._reversed(order) == 0
            RefundService.refund_order(order, amount=_eur("30.00"))

        assert self._reversed(order) == 50

    def test_a_refund_of_the_card_alone_does_not_reverse_them(self):
        """The provider's money is back but the gift card and points are
        not: the order is not refunded, so what it earned stays."""
        order, _cards = _order()
        self._earned(order)

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("40.00"))

        assert self._reversed(order) == 0
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED

    def test_the_history_says_what_went_back_onto_cards_and_points(self):

        order, _cards = _order(
            card="40.00", gift="40.00", points_value="20.00", points=2000
        )

        with FakeStripeRefunds():
            RefundService.refund_order(
                order, amount=_eur("70.00"), reason="Two items back"
            )

        [note] = [
            row.new_value["note"]
            for row in OrderHistory.objects.filter(
                order=order, change_type="NOTE"
            )
            if row.new_value["note"].startswith("Returned ")
        ]
        assert "20.00" in note or "20,00" in note
        assert "1000 loyalty points" in note
        assert "Two items back" in note

    def test_no_refund_email_is_sent_for_value_that_moved_no_money(self):

        order, _cards = _order(card="0.00", gift="25.00")

        RefundService.refund_order(order, amount=_eur("25.00"))

        assert not [
            m
            for m in mail.outbox
            if "refund_confirmation" in m.extra_headers.get("List-ID", "")
        ]


class TestAStalledStoredShareCanBeFinished:
    """The card share of a full refund went through and the gift card share
    stopped: it holds everything that was left, so nothing is refundable,
    yet it must still be finishable from the order."""

    def _stalled(self):

        order, [card] = _order(status=OrderStatus.RETURNED)
        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("40.00"))
        attempt = RefundAttempt.objects.create(
            order=order,
            charge=None,
            kind="STORED_VALUE",
            amount=_eur("60.00"),
        )
        RefundAttempt.objects.filter(pk=attempt.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        assert PaymentLedger.refundable_value(order) == 0
        return order, card, attempt

    def test_the_refund_stays_open_until_it_is_finished(self):
        order, card, attempt = self._stalled()

        assert PaymentLedger.refund_open(order) is True

        RefundService.refund_order(order, amount=_eur("60.00"))

        attempt.refresh_from_db()
        assert attempt.status == RefundAttemptStatus.SETTLED
        assert card.balance == _eur("60.00")
        assert PaymentLedger.refund_open(order) is False

    def test_the_dialog_offers_the_share_that_stopped(self):

        order, _card, _attempt = self._stalled()
        request = RequestFactory().post("/")
        request.user = UserAccountFactory(is_superuser=True, is_staff=True)

        form = ReturnOrderForm(request, order.pk)

        assert form.fields["amount"].initial == Decimal("60.00")
        assert "60.00" in str(form.fields["amount"].help_text)


class TestAClaimedStoredShareIsHeldBack:
    def test_a_pending_share_cannot_be_refunded_again(self):
        order, _cards = _order(card="0.00", gift="25.00")
        RefundAttempt.objects.create(
            order=order,
            charge=None,
            kind="STORED_VALUE",
            amount=_eur("20.00"),
        )

        assert PaymentLedger.refundable_value(order) == Decimal("5.00")
        with pytest.raises(PaymentError):
            RefundService.refund_order(order, amount=_eur("6.00"))
        assert _credited(order) == 0


class TestWhatIsReportedIsWhatWentBack:
    def test_a_cancel_that_returned_part_first_shrinks_the_report(self):
        """The attempt claimed 25, but 20 had already gone back (a cancel
        credited it): only the 5 that was still owed is reported."""

        order, _cards = _order(card="0.00", gift="25.00")
        RefundAttempt.objects.create(
            order=order,
            charge=None,
            kind="STORED_VALUE",
            amount=_eur("25.00"),
        )
        GiftCardService.credit_refund(
            order, Decimal("20.00"), refund_attempt=_attempt(order)
        )

        result = RefundService.refund_order(order, amount=_eur("25.00"))

        assert result.stored == _eur("5.00")
        assert result.value_returned == _eur("5.00")
        assert _credited(order) == Decimal("25.00")

    def test_a_point_is_worth_the_same_to_the_refund_and_its_record(self):
        """70 points for 10.00: the second one is worth 0.15, not the 0.14
        of a seventieth, because the first took 0.14 off what is left."""
        order, _cards = _order(
            card="0.00", gift="0.00", points_value="10.00", points=70
        )

        first = RefundService.refund_order(order, amount=_eur("0.01"))
        second = RefundService.refund_order(order, amount=_eur("0.15"))

        assert first.stored == _eur("0.14")
        assert second.stored == _eur("0.15")
        assert _restored(order) == 2

    def test_points_are_reported_at_what_they_were_worth(self):
        order, _cards = _order(
            card="0.00", gift="0.00", points_value="20.00", points=2000
        )

        result = RefundService.refund_order(order, amount=_eur("10.00"))

        assert _restored(order) == 1000
        assert result.stored == _eur("10.00")


class TestARefundAfterAChargeback:
    def test_the_earned_points_still_come_off_when_the_provider_is_all_gone(
        self,
    ):
        """EUR 40 card, EUR 60 gift card. A lost dispute takes EUR 20, staff
        refund the other EUR 20: the provider's money is all back or gone,
        the order stays PARTIALLY_REFUNDED (the cards are for staff to
        decide after a chargeback), and the points it earned are reversed
        all the same."""

        order, _cards = _order()
        PointsTransaction.objects.create(
            user=order.user,
            points=50,
            transaction_type=TransactionType.EARN,
            reference_order=order,
        )
        charge = order.payment_transactions.get()
        LedgerEntries.record_chargeback(
            order, charge=charge, amount=_eur("20.00"), reference="dp_1"
        )

        with FakeStripeRefunds():
            result = RefundService.refund_order(order, amount=_eur("20.00"))

        assert result.complete is True
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
        assert PaymentLedger.fully_returned(order) is True
        reversed_points = -sum(
            PointsTransaction.objects.filter(
                reference_order=order,
                transaction_type=TransactionType.ADJUST,
                points__lt=0,
            ).values_list("points", flat=True)
        )
        assert reversed_points == 50
        assert not [
            kind
            for kind in order.payment_transactions.values_list(
                "kind", flat=True
            )
            if kind == PaymentTransactionKind.REFUND_REVERSAL
        ]


class TestHighValuePointsRoundingAndZeroReturn:
    """django#1114: when a loyalty point is worth more than one cent,
    rounding points up (never past points_left) guarantees the returned
    value covers the requested amount so a withdrawal statement cannot stay
    stuck short, and a stored-value refund that returns nothing declines
    instead of reporting success."""

    def test_split_stored_value_rounds_points_up_within_points_left(self):
        # 333 points worth 10.00 (~3 cents/pt): even a 0.01 refund gets 1 pt.
        stored_333 = StoredValue(
            gift_card_total=Decimal("0.00"),
            gift_card_returned=Decimal("0.00"),
            points_spent=333,
            points_restored=277,
            points_value=Decimal("10.00"),
        )
        assert StoredValues.split_stored_value(stored_333, Decimal("0.01")) == (
            Decimal("0.00"),
            1,
        )

        # 70 points worth 10.00 (~14 cents/pt): 8.33 needs ceil(58.31) = 59 pts.
        stored_70 = StoredValue(
            gift_card_total=Decimal("0.00"),
            gift_card_returned=Decimal("0.00"),
            points_spent=70,
            points_restored=0,
            points_value=Decimal("10.00"),
        )
        assert StoredValues.split_stored_value(stored_70, Decimal("8.33")) == (
            Decimal("0.00"),
            59,
        )

        # Exact 100 pts/EUR ratio does not over-round.
        stored_exact = StoredValue(
            gift_card_total=Decimal("0.00"),
            gift_card_returned=Decimal("0.00"),
            points_spent=1000,
            points_restored=0,
            points_value=Decimal("10.00"),
        )
        assert StoredValues.split_stored_value(
            stored_exact, Decimal("8.33")
        ) == (Decimal("0.00"), 833)

        # Gift card and high-value points: what whole points fall short of
        # goes onto the card, so exactly the amount asked for goes back.
        stored_mixed = StoredValue(
            gift_card_total=Decimal("5.00"),
            gift_card_returned=Decimal("0.00"),
            points_spent=70,
            points_restored=0,
            points_value=Decimal("10.00"),
        )
        gc, pts = StoredValues.split_stored_value(stored_mixed, Decimal("8.33"))
        assert gc == Decimal("2.90")
        assert pts == 38
        returned_val = gc + (Decimal("10.00") * pts / 70).quantize(
            Decimal("0.01")
        )
        assert returned_val == Decimal("8.33")

        # Points worth a euro each: no whole point over what was asked.
        stored_euro = StoredValue(
            gift_card_total=Decimal("10.00"),
            gift_card_returned=Decimal("0.00"),
            points_spent=10,
            points_restored=0,
            points_value=Decimal("10.00"),
        )
        assert StoredValues.split_stored_value(
            stored_euro, Decimal("10.01")
        ) == (Decimal("5.01"), 5)

    @pytest.mark.parametrize(("points", "expected_pts"), [(333, 278), (70, 59)])
    def test_withdrawal_refund_with_high_value_points_closes_statement(
        self, points, expected_pts
    ):
        """Reproduces #1114: 3 units worth 20.00 (card 20.00, 10.00 in
        high-value points; 15.00 goodwill refunded on card, leaving 5.00 card
        + 10.00 points). Refunding 2 units (13.33) for a withdrawal statement
        returns 5.00 card + enough points to cover 8.33 and closes the
        statement."""
        order, _cards = _order(
            card="20.00",
            gift="0.00",
            points_value="10.00",
            points=points,
        )
        item = OrderItemFactory(
            order=order,
            quantity=3,
            price=_eur("10.00"),
            discount_allocation=_eur("10.00"),
        )
        with FakeStripeRefunds(id_prefix="re_gw"):
            gw = RefundService.refund_order(order, amount=_eur("15.00"))
        assert gw.complete is True

        statement = accepted_statement(order, (item, 2))
        with FakeStripeRefunds(id_prefix="re_wd"):
            result = RefundService.refund_order(
                order, lines=[(item, 2)], withdrawal=statement
            )

        assert result.complete is True
        assert result.refunded == _eur("5.00")
        assert _restored(order) == expected_pts
        assert result.stored is not None
        assert result.stored.amount >= Decimal("8.33")
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED

    def test_stored_value_refund_returning_nothing_declines_and_drops_allocation(
        self,
    ):
        """If all stored value was already returned before the attempt ran,
        the attempt must decline (not settle as success with 0.00)."""
        order, _cards = _order(card="0.00", gift="25.00")
        attempt = RefundAttempt.objects.create(
            order=order,
            charge=None,
            kind="STORED_VALUE",
            amount=_eur("25.00"),
        )
        CreditAllocation.objects.create(
            order=order,
            refund_attempt=attempt,
            rate=Decimal("24.00"),
            amount=_eur("25.00"),
        )
        # Simulate a racing cancel returning all 25.00 first.
        GiftCardService.credit_refund(
            order, Decimal("25.00"), refund_attempt=_attempt(order)
        )

        result = RefundService.refund_order(order, amount=_eur("25.00"))

        attempt.refresh_from_db()
        assert result.complete is False
        assert result.declined is not None
        assert result.stored == _eur("0.00")
        assert attempt.status == RefundAttemptStatus.DECLINED
        assert not CreditAllocation.objects.filter(
            refund_attempt=attempt
        ).exists()
        assert OrderHistory.objects.filter(
            order=order,
            change_type="NOTE",
            new_value__note__startswith=(
                "Refund via gift cards and points was not processed"
            ),
        ).exists()
