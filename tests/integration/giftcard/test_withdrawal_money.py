"""What a withdrawn gift card purchase owes, event by event: the table of
``docs/order/withdrawal.md`` §7.6, one case per row, through the public API,
the Stripe webhooks and staff's moves."""

from __future__ import annotations

from decimal import Decimal

import pytest

from giftcard.enum import (
    GiftCardWithdrawalStatus,
)
from order.webhooks.stripe.refunds import (
    handle_stripe_charge_refunded,
    handle_stripe_refund_made,
)
from tests.utils.gift_card_story import BUYER, INTENT, Story
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("money_store"),
]


S, R, X = (
    GiftCardWithdrawalStatus.SUBMITTED,
    GiftCardWithdrawalStatus.REFUNDED,
    GiftCardWithdrawalStatus.REJECTED,
)

#: events, card, back, owed, lost, statement, lookup, emails
TABLE = {
    "none": ([], 50, 0, 50, 0, None, 50, []),
    "spend 30": ([("spend", 30)], 20, 0, 20, 0, None, 20, []),
    "spend 50": ([("spend", 50)], 0, 0, 0, 0, None, 404, []),
    "statement": (
        ["withdraw"],
        50,
        0,
        50,
        0,
        S,
        404,
        [("buyer", 50), ("store", 50)],
    ),
    "spend 30, statement": (
        [("spend", 30), "withdraw"],
        20,
        0,
        20,
        0,
        S,
        404,
        [("buyer", 20), ("store", 20)],
    ),
    "spend 30, returned, statement": (
        [("spend", 30), "order_returned", "withdraw"],
        50,
        0,
        50,
        0,
        S,
        404,
        [("buyer", 50), ("store", 50)],
    ),
    "spend 30, statement, returned": (
        [("spend", 30), "withdraw", "order_returned"],
        50,
        0,
        50,
        0,
        S,
        404,
        [("buyer", 20), ("store", 20)],
    ),
    "provider refunds 10": (
        [("provider_refunds", 10)],
        50,
        10,
        40,
        0,
        None,
        40,
        [],
    ),
    "provider refunds 10, statement": (
        [("provider_refunds", 10), "withdraw"],
        50,
        10,
        40,
        0,
        S,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "statement, provider refunds 20": (
        ["withdraw", ("provider_refunds", 20)],
        50,
        20,
        30,
        0,
        S,
        404,
        [("buyer", 50), ("store", 50)],
    ),
    "closed by the provider": (
        [("spend", 30), "withdraw", ("provider_refunds", 20)],
        0,
        20,
        0,
        0,
        R,
        404,
        [("buyer", 20), ("store", 20)],
    ),
    "closed, returned": (
        [("spend", 30), "withdraw", ("provider_refunds", 20), "order_returned"],
        30,
        20,
        30,
        0,
        S,
        404,
        [("buyer", 20), ("store", 20), ("store", 30)],
    ),
    "closed, returned, provider refunds 30": (
        [
            ("spend", 30),
            "withdraw",
            ("provider_refunds", 20),
            "order_returned",
            ("provider_refunds", 30),
        ],
        0,
        50,
        0,
        0,
        R,
        404,
        [("buyer", 20), ("store", 20), ("store", 30)],
    ),
    "staff paid by hand": (
        [("spend", 30), "withdraw", "staff_paid"],
        0,
        20,
        0,
        0,
        R,
        404,
        [("buyer", 20), ("store", 20)],
    ),
    "by hand, returned": (
        [("spend", 30), "withdraw", "staff_paid", "order_returned"],
        30,
        20,
        30,
        0,
        S,
        404,
        [("buyer", 20), ("store", 20), ("store", 30)],
    ),
    "by hand, returned, provider refunds 30": (
        [
            ("spend", 30),
            "withdraw",
            "staff_paid",
            "order_returned",
            ("provider_refunds", 30),
        ],
        0,
        50,
        0,
        0,
        R,
        404,
        [("buyer", 20), ("store", 20), ("store", 30)],
    ),
    "provider refunds 30 for 20 owed, returned": (
        [("spend", 30), "withdraw", ("provider_refunds", 30), "order_returned"],
        30,
        30,
        20,
        0,
        S,
        404,
        [("buyer", 20), ("store", 20), ("store", 20)],
    ),
    "staff remove 10": ([("staff_adjusts", -10)], 40, 0, 40, 0, None, 40, []),
    "staff remove 10 and put it back": (
        [("staff_adjusts", -10), ("staff_adjusts", 10)],
        50,
        0,
        50,
        0,
        None,
        50,
        [],
    ),
    "provider refunds 10, staff remove 10": (
        [("provider_refunds", 10), ("staff_adjusts", -10)],
        40,
        10,
        40,
        0,
        None,
        40,
        [],
    ),
    "statement, staff adjust": (
        ["withdraw", "admin_adjust_is_refused"],
        50,
        0,
        50,
        0,
        S,
        404,
        [("buyer", 50), ("store", 50)],
    ),
    "closed, the refund fails": (
        [("spend", 30), "withdraw", ("provider_refunds", 20), "refund_fails"],
        0,
        0,
        20,
        0,
        S,
        404,
        [("buyer", 20), ("store", 20), ("store", 20), ("refund failed", 20)],
    ),
    "refunded in full, the refund fails": (
        ["withdraw", ("provider_refunds", 50), "refund_fails"],
        0,
        0,
        50,
        0,
        S,
        404,
        [("buyer", 50), ("store", 50), ("store", 50), ("refund failed", 50)],
    ),
    "partly refunded, the refund fails": (
        [("spend", 30), "withdraw", ("provider_refunds", 10), "refund_fails"],
        20,
        0,
        20,
        0,
        S,
        404,
        [("buyer", 20), ("store", 20), ("refund failed", 10)],
    ),
    "statement, reject": (
        ["withdraw", "reject"],
        50,
        0,
        50,
        0,
        X,
        50,
        [("buyer", 50), ("store", 50)],
    ),
    "money back, reject": (
        [("spend", 30), "withdraw", ("provider_refunds", 5), "reject"],
        20,
        5,
        15,
        0,
        S,
        404,
        [("buyer", 20), ("store", 20)],
    ),
    "statement, dispute lost": (
        ["withdraw", "dispute_lost"],
        0,
        0,
        0,
        0,
        R,
        404,
        [("buyer", 50), ("store", 50)],
    ),
    "removed, refunded in the rest": (
        [("staff_adjusts", -10), "withdraw", ("provider_refunds", 40)],
        0,
        40,
        0,
        0,
        R,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "removed, paid by hand": (
        [("staff_adjusts", -10), "withdraw", "staff_paid"],
        0,
        40,
        0,
        0,
        R,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "removed, spent, paid by hand, returned": (
        [
            ("staff_adjusts", -10),
            ("spend", 20),
            "withdraw",
            "staff_paid",
            "order_returned",
        ],
        20,
        20,
        20,
        0,
        S,
        404,
        [("buyer", 20), ("store", 20), ("store", 20)],
    ),
    "removed, refunded, statement, adjust, refunded": (
        [
            ("staff_adjusts", -10),
            ("provider_refunds", 10),
            "withdraw",
            "admin_adjust_is_refused",
            ("provider_refunds", 40),
        ],
        0,
        50,
        0,
        0,
        R,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "refunded in full, the refund fails, reject": (
        ["withdraw", ("provider_refunds", 50), "refund_fails", "reject"],
        50,
        0,
        50,
        0,
        X,
        50,
        [("buyer", 50), ("store", 50), ("store", 50), ("refund failed", 50)],
    ),
    "closed, the refund fails, reject": (
        [
            ("spend", 30),
            "withdraw",
            ("provider_refunds", 20),
            "refund_fails",
            "reject",
        ],
        20,
        0,
        20,
        0,
        X,
        20,
        [("buyer", 20), ("store", 20), ("store", 20), ("refund failed", 20)],
    ),
    "removed, refunded, statement, refunded": (
        [
            ("staff_adjusts", -10),
            ("provider_refunds", 10),
            "withdraw",
            ("provider_refunds", 40),
        ],
        0,
        50,
        0,
        0,
        R,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "removed, statement, refunded, dispute lost": (
        [
            ("staff_adjusts", -10),
            "withdraw",
            ("provider_refunds", 40),
            "dispute_lost",
        ],
        0,
        40,
        0,
        0,
        R,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "closed, dispute lost": (
        [("spend", 30), "withdraw", ("provider_refunds", 20), "dispute_lost"],
        0,
        20,
        0,
        30,
        R,
        404,
        [("buyer", 20), ("store", 20), ("loss", 30)],
    ),
    "expired, statement, refunded": (
        ["expires", "withdraw", ("provider_refunds", 50)],
        0,
        50,
        0,
        0,
        R,
        404,
        [("buyer", 50), ("store", 50)],
    ),
    "spend 30, statement, refunded in full": (
        [("spend", 30), "withdraw", ("provider_refunds", 50)],
        0,
        50,
        0,
        30,
        R,
        404,
        [("buyer", 20), ("store", 20), ("loss", 30)],
    ),
    "spend 30, statement, refunded in full, returned": (
        [("spend", 30), "withdraw", ("provider_refunds", 50), "order_returned"],
        30,
        50,
        0,
        0,
        R,
        404,
        [("buyer", 20), ("store", 20), ("loss", 30)],
    ),
    "spend 30, statement, refunded in full, it fails, refunds 20": (
        [
            ("spend", 30),
            "withdraw",
            ("provider_refunds", 50),
            "refund_fails",
            ("provider_refunds", 20),
        ],
        0,
        20,
        0,
        0,
        R,
        404,
        [
            ("buyer", 20),
            ("store", 20),
            ("loss", 30),
            ("store", 20),
            ("refund failed", 50),
        ],
    ),
    "statement, paid by hand, dispute lost": (
        ["withdraw", "staff_paid", "dispute_lost"],
        0,
        50,
        0,
        50,
        R,
        404,
        [("buyer", 50), ("store", 50), ("loss", 50)],
    ),
    "one refund before, two after, two fail, reject": (
        [
            ("provider_refunds", 25),
            "withdraw",
            ("provider_refunds", 25),
            ("refund_fails", 0),
            ("provider_refunds", 25),
            ("refund_fails", 1),
            "reject",
        ],
        0,
        25,
        25,
        0,
        S,
        404,
        [
            ("buyer", 25),
            ("store", 25),
            ("store", 25),
            ("refund failed", 25),
            ("store", 25),
            ("refund failed", 25),
        ],
    ),
    "a refund before fails after the rest was refunded": (
        [
            ("provider_refunds", 25),
            ("staff_adjusts", -5),
            "withdraw",
            ("provider_refunds", 20),
            ("provider_refunds", 5),
            ("refund_fails", 0),
        ],
        0,
        25,
        20,
        0,
        S,
        404,
        [("buyer", 25), ("store", 25), ("store", 20), ("refund failed", 25)],
    ),
    "no statement, refunded in full, it fails": (
        [("provider_refunds", 50), "refund_fails"],
        0,
        0,
        0,
        0,
        None,
        404,
        [("failed, voided", 50)],
    ),
    "no statement, spend 30, refunded in full, it fails": (
        [("spend", 30), ("provider_refunds", 50), "refund_fails"],
        0,
        0,
        0,
        0,
        None,
        404,
        [("loss", 30), ("failed, voided", 50)],
    ),
    "dispute opened": (
        ["dispute_opened"],
        50,
        0,
        50,
        0,
        None,
        50,
        [("dispute", None)],
    ),
    "dispute won": (
        ["dispute_opened", "dispute_won"],
        50,
        0,
        50,
        0,
        None,
        50,
        [("dispute", None)],
    ),
    "spend 30, dispute lost": (
        [("spend", 30), "dispute_opened", "dispute_lost"],
        0,
        0,
        0,
        30,
        None,
        404,
        [("dispute", None), ("loss", 30)],
    ),
    "statement, dispute opened": (
        ["withdraw", "dispute_opened"],
        50,
        0,
        50,
        0,
        S,
        404,
        [("buyer", 50), ("store", 50), ("dispute, on hold", 50)],
    ),
    "statement, dispute won": (
        ["withdraw", "dispute_opened", "dispute_won"],
        50,
        0,
        50,
        0,
        S,
        404,
        [("buyer", 50), ("store", 50), ("dispute, on hold", 50), ("store", 50)],
    ),
    "dispute opened, statement": (
        ["dispute_opened", "withdraw"],
        50,
        0,
        50,
        0,
        S,
        404,
        [("dispute", None), ("buyer", 50), ("store, on hold", 50)],
    ),
    "refund fails in an open dispute": (
        [
            "withdraw",
            ("provider_refunds", 50),
            "dispute_opened",
            "refund_fails",
        ],
        0,
        0,
        50,
        0,
        S,
        404,
        [
            ("buyer", 50),
            ("store", 50),
            ("dispute", None),
            ("store, on hold", 50),
            ("failed, on hold", 50),
        ],
    ),
    "refund fails in an open dispute, lost": (
        [
            "withdraw",
            ("provider_refunds", 50),
            "dispute_opened",
            "refund_fails",
            "dispute_lost",
        ],
        0,
        0,
        0,
        0,
        R,
        404,
        [
            ("buyer", 50),
            ("store", 50),
            ("dispute", None),
            ("store, on hold", 50),
            ("failed, on hold", 50),
        ],
    ),
    "refund fails in an open dispute, won": (
        [
            "withdraw",
            ("provider_refunds", 50),
            "dispute_opened",
            "refund_fails",
            "dispute_won",
        ],
        0,
        0,
        50,
        0,
        S,
        404,
        [
            ("buyer", 50),
            ("store", 50),
            ("dispute", None),
            ("store, on hold", 50),
            ("failed, on hold", 50),
            ("store", 50),
        ],
    ),
    "refund fails in an open dispute, paid by hand, lost": (
        [
            "withdraw",
            ("provider_refunds", 50),
            "dispute_opened",
            "refund_fails",
            "staff_paid",
            "dispute_lost",
        ],
        0,
        50,
        0,
        50,
        R,
        404,
        [
            ("buyer", 50),
            ("store", 50),
            ("dispute", None),
            ("store, on hold", 50),
            ("failed, on hold", 50),
            ("loss", 50),
        ],
    ),
    "refund fails after a lost dispute": (
        [
            "withdraw",
            ("provider_refunds", 50),
            "dispute_opened",
            "dispute_lost",
            "refund_fails",
        ],
        0,
        0,
        0,
        0,
        R,
        404,
        [
            ("buyer", 50),
            ("store", 50),
            ("dispute", None),
            ("failed, dispute lost", 50),
        ],
    ),
    "no statement, spent, refund fails after a lost dispute": (
        [
            ("spend", 30),
            ("provider_refunds", 20),
            "dispute_opened",
            "dispute_lost",
            "refund_fails",
        ],
        0,
        0,
        0,
        30,
        None,
        404,
        [("dispute", None), ("loss", 30), ("failed, dispute lost", 20)],
    ),
    "no statement, refund fails after a lost dispute": (
        [("provider_refunds", 10), "dispute_lost", "refund_fails"],
        0,
        0,
        0,
        0,
        None,
        404,
        [("failed, dispute lost", 10)],
    ),
    "no statement, refund fails in an open dispute": (
        [("provider_refunds", 10), "dispute_opened", "refund_fails"],
        50,
        0,
        50,
        0,
        None,
        50,
        [("dispute", None), ("failed, on hold", 10)],
    ),
    "no statement, voided, it fails, dispute won": (
        [
            ("provider_refunds", 50),
            "refund_fails",
            "dispute_opened",
            "dispute_won",
        ],
        0,
        0,
        0,
        0,
        None,
        404,
        [("failed, voided", 50), ("dispute, on hold", 50), ("pay", 50)],
    ),
    "no statement, voided, it fails in a dispute won": (
        [
            ("provider_refunds", 50),
            "dispute_opened",
            "refund_fails",
            "dispute_won",
        ],
        0,
        0,
        0,
        0,
        None,
        404,
        [("dispute", None), ("failed, on hold", 50), ("pay", 50)],
    ),
}
#: The rows whose rejection is refused.
REFUSED = {
    "money back, reject",
    "one refund before, two after, two fail, reject",
}


@pytest.mark.parametrize("row", TABLE, ids=list(TABLE))
def test_what_is_owed_after_these_events(
    row, django_capture_on_commit_callbacks
):
    events, card, back, owed, lost, statement, lookup, emails = TABLE[row]
    with FakeStripeRefunds() as stripe:
        story = Story(stripe)
        with django_capture_on_commit_callbacks(execute=True):
            story.play(events)

        assert story.outcome() == {
            "card": Decimal(card),
            "back": Decimal(back),
            "owed": Decimal(owed),
            "lost": Decimal(lost),
            "statement": statement,
            "lookup": lookup,
        }
        assert story.emails() == emails
        assert story.refused == (row in REFUSED)


def test_erasing_the_buyer_keeps_what_is_owed(
    django_capture_on_commit_callbacks,
):
    with FakeStripeRefunds() as stripe:
        story = Story(stripe, buyer=UserAccountFactory(email=BUYER))
        with django_capture_on_commit_callbacks(execute=True):
            story.play([("spend", 30), "withdraw", "erase_buyer"])

        assert story.outcome() == {
            "card": Decimal(20),
            "back": Decimal(0),
            "owed": Decimal(20),
            "lost": Decimal(0),
            "statement": S,
            "lookup": 404,
        }
        assert story.statement().full_name != "Maria Buyer"


def test_a_refund_that_needed_the_buyer_closes_the_statement_when_made(
    django_capture_on_commit_callbacks,
):
    """``requires_action`` at ``charge.refunded``, ``succeeded`` later."""
    with FakeStripeRefunds() as stripe:
        story = Story(stripe)
        with django_capture_on_commit_callbacks(execute=True):
            story.withdraw()
            refund = stripe.refunded(INTENT, 5000, status="requires_action")
            handle_stripe_charge_refunded(
                sender=None,
                event=story.event(
                    "charge.refunded",
                    {"id": "ch_1", "payment_intent": INTENT},
                ),
            )
            assert story.statement().status == S

            refund.status = "succeeded"
            handle_stripe_refund_made(
                sender=None,
                event=story.event(
                    "refund.updated",
                    {
                        "id": refund.id,
                        "payment_intent": INTENT,
                        "amount": refund.amount,
                        "currency": "eur",
                    },
                ),
            )

        assert story.statement().status == R


def test_a_refund_made_before_the_statement_closes_it_when_it_succeeds(
    django_capture_on_commit_callbacks,
):
    """It counts as made before the statement, so nothing was paid since."""
    with FakeStripeRefunds() as stripe:
        story = Story(stripe)
        with django_capture_on_commit_callbacks(execute=True):
            story.spend(30)
            refund = stripe.refunded(INTENT, 2000, status="requires_action")
            story.withdraw()
            assert story.statement().status == S

            refund.status = "succeeded"
            handle_stripe_refund_made(
                sender=None,
                event=story.event(
                    "refund.updated",
                    {
                        "id": refund.id,
                        "payment_intent": INTENT,
                        "amount": refund.amount,
                        "currency": "eur",
                    },
                ),
            )
            story.reject()

        assert story.refused
        assert story.statement().refunded_since == 0
        assert story.outcome() == {
            "card": Decimal(0),
            "back": Decimal(20),
            "owed": Decimal(0),
            "lost": Decimal(0),
            "statement": R,
            "lookup": 404,
        }


@pytest.mark.parametrize(
    ("spent", "paid"), [(0, 50), (30, 20)], ids=["unused", "partly spent"]
)
def test_what_staff_paid_is_lost_when_the_payment_is_reversed(
    spent, paid, django_capture_on_commit_callbacks
):
    with FakeStripeRefunds() as stripe:
        story = Story(stripe)
        with django_capture_on_commit_callbacks(execute=True):
            if spent:
                story.spend(spent)
            story.withdraw()
            story.staff_paid()
            story.dispute_lost()

        purchase = story.purchase_row()
        assert (purchase.refunded_by_staff, purchase.unrecovered_amount) == (
            Decimal(paid),
            Decimal(50),
        )
