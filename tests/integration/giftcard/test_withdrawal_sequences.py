"""Random sequences of what can happen to a gift card purchase's money,
disputes and expiry included, checked after every event against a model
written from ``docs/order/withdrawal.md`` §7.6 alone
(``tests/utils/gift_card_money.py``). Seeded: a failure names its seed and the
events that led to it."""

from __future__ import annotations

from collections import Counter

import pytest
from django.core import mail

from giftcard.enum import GiftCardStatus
from giftcard.withdrawals import GiftCardWithdrawalService
from tests.utils.gift_card_money import Money, sequence
from tests.utils.gift_card_story import Story
from tests.utils.stripe_refunds import FakeStripeRefunds

SEEDS = range(9, 33)
LENGTH = 12


def _recorded(story: Story) -> dict[str, object]:
    purchase = story.purchase_row()
    story.card.refresh_from_db()
    statement = story.statement()
    offer = GiftCardWithdrawalService.offer(purchase)
    return {
        "card": story.card.balance.amount,
        "blocked": story.card.status == GiftCardStatus.DISABLED,
        "refunded": purchase.refunded_amount,
        "by staff": purchase.refunded_by_staff,
        "owed": GiftCardWithdrawalService.owed(purchase),
        "lost": purchase.unrecovered_amount,
        "statement": None if statement is None else statement.status,
        "offered": None if offer is None else offer.refund,
        "mails": story.emails(),
    }


def _expected(money: Money) -> dict[str, object]:
    return {
        "card": money.balance,
        "blocked": money.blocked,
        "refunded": money.refunded,
        "by staff": money.by_staff,
        "owed": money.owed,
        "lost": money.lost,
        "statement": money.statement,
        "offered": money.offered,
        "mails": money.mails,
    }


@pytest.mark.django_db
@pytest.mark.usefixtures("money_store")
@pytest.mark.parametrize("seed", SEEDS)
def test_the_money_adds_up_after_every_event(seed):
    money = Money()
    done = []
    with FakeStripeRefunds() as stripe:
        story = Story(stripe)
        for event in sequence(seed, LENGTH):
            mail.outbox.clear()
            money.mails.clear()
            money.apply(event)
            story.play([event])
            done.append(event)

            assert _recorded(story) == _expected(money), done


def test_the_sequences_reach_what_they_are_for():
    """Fewer or shorter sequences must not quietly stop covering an event or
    a mail."""
    events: Counter[str] = Counter()
    mails: Counter[str] = Counter()
    for seed in SEEDS:
        money = Money()
        for event in sequence(seed, LENGTH):
            money.apply(event)
            events[event if isinstance(event, str) else event[0]] += 1
        mails.update(told for told, _amount in money.mails)

    assert set(events) == {
        "spend",
        "order_returned",
        "staff_adjusts",
        "expires",
        "withdraw",
        "reject",
        "staff_paid",
        "provider_refunds",
        "refund_fails",
        "dispute_opened",
        "dispute_lost",
        "dispute_won",
    }
    assert set(mails) == {
        "buyer",
        "store",
        "store, on hold",
        "loss",
        "pay",
        "refund failed",
        "failed, voided",
        "failed, on hold",
        "failed, dispute lost",
        "dispute",
        "dispute, on hold",
    }
