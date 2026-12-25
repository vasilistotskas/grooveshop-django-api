"""A gift card whose payment is in dispute pays for nothing until the dispute
is won: the table of ``docs/order/withdrawal.md`` §7.6, "On hold", one case per
row, through the Stripe webhooks, the checkout and the public API."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting
from rest_framework.test import APIClient

from giftcard.enum import GiftCardDisputeStatus, GiftCardTransactionKind
from giftcard.factories import GiftCardFactory, GiftCardPurchaseFactory
from giftcard.models import GiftCard, GiftCardPurchase, GiftCardTransaction
from giftcard.services import GiftCardError, GiftCardService
from order.exceptions import InvalidGiftCardError
from order.models.order import Order
from tests.utils.concurrency import in_thread
from tests.utils.gift_card_story import Story
from tests.utils.guest_checkout import GuestCheckout
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("money_store"),
]

HELD, UNUSABLE = "gift_card_on_hold", "gift_card_not_redeemable"
OPEN, WON, LOST = "dispute_opened", "dispute_won", "dispute_lost"
SPEND = ("spend", 30)


def _told(code: str) -> str:
    return (
        f"Gift card {code} is on hold: the payment that bought it is disputed "
        "with the bank. It can be used again if the dispute closes in the "
        "store's favour."
    )


def _pays(card: GiftCard) -> int | str:
    """What a checkout of 100 can take from *card*, or why it is refused."""
    try:
        plan = GiftCardService.plan_redemption(
            [card.code], Money(100, "EUR"), without=()
        )
    except GiftCardError as refused:
        return refused.reason
    return int(plan.amount.amount)


#: events, balance, what the card pays, lost
TABLE = {
    "none": ([], 50, 50, 0),
    "opened": ([OPEN], 50, HELD, 0),
    "opened, won": ([OPEN, WON], 50, 50, 0),
    "opened, lost": ([OPEN, LOST], 0, UNUSABLE, 0),
    "spend 30, opened": ([SPEND, OPEN], 20, HELD, 0),
    "spend 30, opened, won": ([SPEND, OPEN, WON], 20, 20, 0),
    "spend 30, opened, lost": ([SPEND, OPEN, LOST], 0, UNUSABLE, 30),
    "spend 50, opened": ([("spend", 50), OPEN], 0, UNUSABLE, 0),
    "spend 30, opened, returned": (
        [SPEND, OPEN, "order_returned"],
        50,
        HELD,
        0,
    ),
    "spend 30, opened, returned, won": (
        [SPEND, OPEN, "order_returned", WON],
        50,
        50,
        0,
    ),
    "spend 30, opened, lost, returned": (
        [SPEND, OPEN, LOST, "order_returned"],
        30,
        UNUSABLE,
        0,
    ),
    "opened, statement": ([OPEN, "withdraw"], 50, UNUSABLE, 0),
    "opened, statement, rejected": ([OPEN, "withdraw", "reject"], 50, HELD, 0),
    "opened, statement, rejected, won": (
        [OPEN, "withdraw", "reject", WON],
        50,
        50,
        0,
    ),
    "opened, won, the late notice": ([OPEN, WON, OPEN], 50, 50, 0),
    "refunded 20, opened": (
        [("provider_refunds", 20), OPEN],
        50,
        HELD,
        0,
    ),
}


@pytest.mark.parametrize("row", TABLE, ids=list(TABLE))
def test_what_the_card_pays_after_these_events(
    row, django_capture_on_commit_callbacks
):
    events, balance, pays, lost = TABLE[row]
    with FakeStripeRefunds() as stripe:
        story = Story(stripe)
        with django_capture_on_commit_callbacks(execute=True):
            story.play(events)

    card = GiftCard.objects.get(pk=story.card.pk)
    assert (
        card.balance.amount,
        _pays(card),
        story.purchase_row().unrecovered_amount,
    ) == (Decimal(balance), pays, Decimal(lost))


def _bought(amount: int = 50) -> tuple[GiftCardPurchase, GiftCard]:
    purchase = GiftCardPurchaseFactory(amount=Money(amount, "EUR"))
    card = GiftCardService.complete_purchase(purchase)
    assert card is not None
    return purchase, card


def test_a_new_round_of_a_won_dispute_holds_the_card_again():
    """Viva numbers a payment's disputes alike and is read for how it stands."""
    purchase, card = _bought()
    GiftCardService.open_dispute(purchase, "sale", read_now=True)
    GiftCardService.win_dispute(purchase, "sale")
    assert _pays(card) == 50

    GiftCardService.open_dispute(purchase, "sale", read_now=True)

    assert _pays(card) == HELD


def test_winning_a_dispute_another_one_replaced_releases_nothing():
    purchase, card = _bought()
    GiftCardService.open_dispute(purchase, "dp_a")
    since = purchase.disputed_at
    GiftCardService.open_dispute(purchase, "dp_b")

    GiftCardService.win_dispute(purchase, "dp_a")
    assert _pays(card) == HELD
    purchase.refresh_from_db()
    assert purchase.disputed_at == since

    GiftCardService.win_dispute(purchase, "dp_b")
    assert _pays(card) == 50


def test_a_card_staff_issued_is_never_on_hold():
    purchase, _card = _bought()
    GiftCardService.open_dispute(purchase, "dp_1")

    assert _pays(GiftCardFactory(initial_value=Money(50, "EUR"))) == 50


def test_one_held_card_refuses_the_order_and_is_named():
    purchase, held = _bought()
    GiftCardService.open_dispute(purchase, "dp_1")
    other = GiftCardFactory(initial_value=Money(50, "EUR"))

    with pytest.raises(GiftCardError) as refused:
        GiftCardService.plan_redemption(
            [other.code, held.code], Money(100, "EUR"), without=()
        )

    assert (refused.value.reason, refused.value.message) == (
        HELD,
        _told(held.code),
    )


# ── the expiry ─────────────────────────────────────────────────────


def _on(day: int):
    return patch(
        "django.utils.timezone.now", return_value=START + timedelta(days=day)
    )


START = timezone.now()


@pytest.mark.parametrize(
    ("expires_on", "left_on"),
    [(100, 140), (20, 60), (-1, -1), (None, None)],
    ids=["ahead", "passes while held", "before the dispute", "never"],
)
def test_a_card_loses_no_validity_while_it_was_on_hold(expires_on, left_on):
    """Held for 40 days, with the daily sweep running on the 30th."""

    def day(number):
        return None if number is None else START + timedelta(days=number)

    purchase, card = _bought()
    GiftCard.objects.filter(pk=card.pk).update(expires_at=day(expires_on))
    with _on(0):
        GiftCardService.open_dispute(purchase, "dp_1")
    with _on(30):
        assert GiftCardService.expire_cards() == 0
    with _on(40):
        GiftCardService.win_dispute(purchase, "dp_1")
        expired = GiftCardService.expire_cards()

    card = GiftCard.objects.get(pk=card.pk)
    assert card.expires_at == day(left_on)
    assert expired == (1 if expires_on == -1 else 0)
    assert card.balance.amount == (0 if expires_on == -1 else 50)


def test_a_dispute_with_no_recorded_start_moves_no_expiry():
    """One the release before this field opened."""
    purchase, card = _bought()
    purchase.dispute_id = "dp_1"
    purchase.dispute_status = GiftCardDisputeStatus.OPEN
    purchase.save()

    assert GiftCardService.win_dispute(purchase, "dp_1")

    assert GiftCard.objects.get(pk=card.pk).expires_at == card.expires_at
    assert _pays(card) == 50


# ── the checkout ───────────────────────────────────────────────────


def _codes(card: GiftCard) -> dict:
    return {"gift_card_codes": [card.code]}


def test_an_order_placed_before_the_dispute_stands_and_no_new_one_is_made():
    purchase, card = _bought(5)
    checkout = GuestCheckout()
    request = checkout.request(extra=_codes(card))
    changed = checkout.request(extra=_codes(card), street="Stadiou")
    first = checkout.order(extra=_codes(card))
    spent = first.gift_card_amount
    GiftCardService.open_dispute(purchase, "dp_1")

    # The same checkout again, and a changed one.
    for again in (request, changed):
        with pytest.raises(InvalidGiftCardError) as refused:
            checkout.order_of(again)
        assert (refused.value.reason, refused.value.message) == (
            HELD,
            _told(card.code),
        )

    [kept] = Order.objects.holding_stock_for_online_payment()
    assert (kept.pk, kept.gift_card_amount) == (first.pk, spent)


def test_ordering_without_the_held_card_gives_it_back_what_it_paid():
    purchase, card = _bought(5)
    checkout = GuestCheckout()
    first = checkout.order(extra=_codes(card))
    assert first.gift_card_amount.amount > 0
    GiftCardService.open_dispute(purchase, "dp_1")

    second = checkout.order()

    assert second.gift_card_amount.amount == 0
    card = GiftCard.objects.get(pk=card.pk)
    assert (card.balance.amount, _pays(card)) == (Decimal(5), HELD)


def _switch_on():
    """A ``transaction=True`` test starts without the fixture's row."""
    Setting.objects.update_or_create(
        name="GIFT_CARDS_ENABLED",
        defaults={"value_type": Setting.TYPE_BOOL, "value_bool": True},
    )


def _take(card: GiftCard) -> None:
    """What order creation does with the card."""
    plan = GiftCardService.plan_redemption(
        [card.code], Money(10, "EUR"), without=(), lock=True
    )
    for locked, amount in plan.per_card:
        GiftCardTransaction.objects.create(
            gift_card=locked,
            kind=GiftCardTransactionKind.REDEEM,
            amount=-amount,
        )


@pytest.mark.django_db(transaction=True)
def test_an_order_that_waits_for_the_dispute_cannot_spend_the_card():
    purchase, card = _bought()
    _switch_on()

    def spend():
        with transaction.atomic():
            _take(card)

    failures: list[BaseException] = []
    with transaction.atomic():
        GiftCardService.open_dispute(purchase, "dp_1")
        order = in_thread(spend, failures)
        waited = order.blocked_within(20)
    order.finish(30)

    assert waited is True
    assert [getattr(f, "reason", f) for f in failures] == [HELD]
    assert card.balance.amount == 50


@pytest.mark.django_db(transaction=True)
def test_a_dispute_that_waits_for_an_order_counts_what_it_spent():
    purchase, card = _bought()
    _switch_on()

    def dispute():
        with transaction.atomic():
            GiftCardService.open_dispute(purchase, "dp_1")

    failures: list[BaseException] = []
    with patch("giftcard.services.send.send_email") as send_email:
        with transaction.atomic():
            _take(card)
            opened = in_thread(dispute, failures)
            waited = opened.blocked_within(20)
        opened.finish(30)

    assert (waited, failures) == (True, [])
    [told] = [call.args for call in send_email.call_args_list]
    assert (told[0], told[1].used) == ("ops.gift_card_reversal", 10)


# ── what the shopper and the staff read ────────────────────────────


def _checked(card: GiftCard) -> dict:
    response = APIClient(HTTP_ACCEPT_LANGUAGE="en").post(
        reverse("giftcard:giftcard-check"), {"code": card.code}, format="json"
    )
    assert response.status_code == 200, response.json()
    return {
        key: response.json().get(key, "absent")
        for key in ("balance", "isRedeemable", "reason", "detail")
    }


def test_the_balance_check_says_why():
    purchase, card = _bought()
    pays = {
        "balance": 50.0,
        "isRedeemable": True,
        "reason": "absent",
        "detail": "absent",
    }
    assert _checked(card) == pays

    GiftCardService.open_dispute(purchase, "dp_1")
    assert _checked(card) == {
        "balance": 50.0,
        "isRedeemable": False,
        "reason": HELD,
        "detail": _told(card.code),
    }

    GiftCardService.win_dispute(purchase, "dp_1")
    assert _checked(card) == pays


def test_my_gift_cards_say_which_is_on_hold():
    purchase, card = _bought()
    GiftCardService.open_dispute(purchase, "dp_1")
    owner = UserAccountFactory()
    GiftCard.objects.filter(pk=card.pk).update(issued_to=owner)
    other = GiftCardFactory(issued_to=owner)
    client = APIClient()
    client.force_authenticate(user=owner)

    for name in ("giftcard:giftcard-mine", "giftcard:giftcard-mine-all"):
        answer = client.get(reverse(name)).json()
        cards = answer if isinstance(answer, list) else answer["results"]
        assert {each["id"]: each["onHold"] for each in cards} == {
            card.pk: True,
            other.pk: False,
        }


@pytest.mark.parametrize("spent", [0, 30])
def test_staff_are_told_of_the_hold_and_what_was_spent(spent):
    with FakeStripeRefunds() as stripe:
        story = Story(stripe)
        if spent:
            story.spend(spent)
        story.dispute_opened()

    [alert] = mail.outbox
    [(html, _type)] = alert.alternatives
    for body in (alert.body, html):
        assert "The card is on hold: it cannot be used to pay" in body
        assert (
            "€30.00 was already spent from the card. If you lose the "
            "dispute, that money is lost." in body
        ) is bool(spent)


def _admin_page(name: str, pk: int) -> str:
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    response = client.get(reverse(f"admin:giftcard_{name}", args=[pk]))
    assert response.status_code == 200
    return response.content.decode()


def test_the_admin_pages_show_the_hold_and_what_was_spent():
    says = "so the card cannot be used to pay. If you win the dispute"
    with FakeStripeRefunds() as stripe:
        story = Story(stripe)
        assert says not in _admin_page("giftcard_change", story.card.pk)
        story.spend(30)
        story.dispute_opened()

    assert says in _admin_page("giftcard_change", story.card.pk)
    page = _admin_page("giftcardpurchase_change", story.purchase.pk)
    assert "Payment dispute" in page
    assert "Disputed since" in page
    assert "€30.00" in page
