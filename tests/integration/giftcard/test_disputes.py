"""Several disputes, reports in any order, and a report that never comes
(``giftcard.disputes``)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import stripe
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.core import mail
from django.db import connection
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money

from giftcard import disputes
from giftcard.admin import GiftCardPurchaseAdmin
from giftcard.enum import GiftCardTransactionKind
from giftcard.factories import GiftCardPurchaseFactory
from giftcard.models import (
    GiftCard,
    GiftCardPurchase,
    GiftCardTransaction,
)
from giftcard.services import GiftCardError, GiftCardService
from order.enum.dispute import DisputeReading
from order.exceptions import PaymentStatusUnavailableError
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments.stripe_provider import StripePaymentProvider
from order.webhooks.viva import disputes as webhook
from order.webhooks.viva.disputes import _process_dispute_event_in_tenant
from tests.utils.stripe_refunds import CREDENTIALS
from tests.utils.viva import FakeVivaApi, retrieve_transaction
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("money_store"),
]

HELD, VOID = "gift_card_on_hold", "gift_card_not_redeemable"
SALE, CODE = "sale-gc-9", "8234567890123499"
STRIPE_DISPUTES = (
    "order.payments.stripe_provider.StripePaymentProvider.read_disputes"
)


def _bought(provider="stripe") -> tuple[GiftCardPurchase, GiftCard]:
    purchase = GiftCardPurchaseFactory(
        amount=Money(50, "EUR"),
        provider_code=provider,
        payment_id="pi_9" if provider == "stripe" else CODE,
    )
    card = GiftCardService.complete_purchase(
        purchase, transaction_id="pi_9" if provider == "stripe" else SALE
    )
    assert card is not None
    mail.outbox.clear()
    return purchase, card


def _pays(card: GiftCard) -> int | str:
    try:
        plan = GiftCardService.plan_redemption(
            [card.code], Money(100, "EUR"), without=()
        )
    except GiftCardError as refused:
        return refused.reason
    return int(plan.amount.amount)


def _standings(purchase: GiftCardPurchase) -> dict[str, str]:
    return dict(purchase.disputes.values_list("dispute_id", "status"))


# ── several, in any order ──────────────────────────────────────────

OPENED = disputes.open_dispute
WINS = disputes.win_dispute
LOSES = disputes.lose_dispute

#: reports in the order they arrive, and what the card pays after each, and
#: how the purchase stands in the end
ORDERS = {
    "one after the other, the first one's notice late": (
        [(OPENED, "a"), (WINS, "a"), (OPENED, "b"), (OPENED, "a"), (WINS, "b")],
        [HELD, 50, HELD, HELD, 50],
        "WON",
    ),
    "two at once, the later won first": (
        [(OPENED, "a"), (OPENED, "b"), (WINS, "b"), (WINS, "a")],
        [HELD, HELD, HELD, 50],
        "WON",
    ),
    "two at once, the earlier won first": (
        [(OPENED, "a"), (OPENED, "b"), (WINS, "a"), (WINS, "b")],
        [HELD, HELD, HELD, 50],
        "WON",
    ),
    "two at once, one lost": (
        [(OPENED, "a"), (OPENED, "b"), (LOSES, "b"), (WINS, "a")],
        [HELD, HELD, VOID, VOID],
        "LOST",
    ),
    "won before it was opened": ([(WINS, "a"), (OPENED, "a")], [50, 50], "WON"),
    "lost before it was opened": (
        [(LOSES, "a"), (OPENED, "a")],
        [VOID, VOID],
        "LOST",
    ),
    "won twice": (
        [(OPENED, "a"), (WINS, "a"), (WINS, "a")],
        [HELD, 50, 50],
        "WON",
    ),
    "a win reported, then a loss": (
        [(OPENED, "a"), (WINS, "a"), (LOSES, "a")],
        [HELD, 50, VOID],
        "LOST",
    ),
}


@pytest.mark.parametrize("name", ORDERS, ids=list(ORDERS))
def test_the_card_pays_only_while_no_dispute_is_open(name):
    reports, pays, stands = ORDERS[name]
    purchase, card = _bought()

    seen = []
    for report, dispute_id in reports:
        purchase.refresh_from_db()
        report(purchase, dispute_id)
        seen.append(_pays(card))

    purchase.refresh_from_db()
    assert (seen, purchase.dispute_status) == (pays, stands)


def test_the_hold_of_two_disputes_is_one_and_gives_back_all_of_it():
    purchase, card = _bought()
    start = timezone.now()

    def on(day):
        return patch(
            "django.utils.timezone.now",
            return_value=start + timedelta(days=day),
        )

    with on(0):
        disputes.open_dispute(purchase, "a")
    with on(10):
        disputes.open_dispute(purchase, "b")
    with on(20):
        disputes.win_dispute(purchase, "a")
    with on(40):
        disputes.win_dispute(purchase, "b")

    after = GiftCard.objects.get(pk=card.pk).expires_at
    assert after - card.expires_at == timedelta(days=40)


# ── what Viva reads ────────────────────────────────────────────────


def _viva_reads(status: str, event: str = "", *, meanwhile=None) -> str:
    """An event of the wallet, with the sale now in *status*. *meanwhile*
    happens between Viva's answer and the purchase's lock."""
    event = event or f"acct-{VivaWebhookEvent.objects.count()}"
    sale = retrieve_transaction(
        orderCode=int(CODE), statusId=status, amount=50.0
    )
    with FakeVivaApi(retrieve=(200, sale)):
        if meanwhile is None:
            _process_dispute_event_in_tenant(sale_id=SALE, transaction_id=event)
        else:
            find = webhook._viva_gift_card_purchase_for

            def found(*args):
                purchase = find(*args)
                meanwhile(purchase)
                return purchase

            with patch.object(
                webhook, "_viva_gift_card_purchase_for", side_effect=found
            ):
                _process_dispute_event_in_tenant(
                    sale_id=SALE, transaction_id=event
                )
    return VivaWebhookEvent.objects.get(transaction_id=event).outcome


@pytest.mark.parametrize(
    ("statuses", "pays", "outcome"),
    [
        (["M", "F"], 50, "PROCESSED"),
        (["M", "R"], 50, "PROCESSED"),
        (["M", "MW"], 50, "PROCESSED"),
        (["M", "MS"], HELD, "SKIPPED"),
        (["M", "E"], HELD, "SKIPPED"),
        (["M", "MA", "MI"], HELD, "SKIPPED"),
        (["M", "F", "M"], HELD, "PROCESSED"),
        (["M", "MW", "MA"], HELD, "PROCESSED"),
        (["M", "F", "ML"], VOID, "PROCESSED"),
        (["M", "F", "F"], 50, "SKIPPED"),
    ],
    ids=lambda value: "-".join(value) if isinstance(value, list) else None,
)
def test_what_the_card_pays_after_viva_reads(statuses, pays, outcome):
    _purchase, card = _bought("viva_wallet")

    outcomes = [_viva_reads(status) for status in statuses]

    assert (_pays(card), outcomes[-1].upper()) == (pays, outcome)


def test_a_sale_nobody_disputes_records_no_dispute():
    purchase, card = _bought("viva_wallet")

    assert _viva_reads("F").upper() == "SKIPPED"

    assert _standings(purchase) == {}
    assert _pays(card) == 50


@pytest.mark.parametrize("stale", ["F", "MW"])
def test_an_answer_older_than_the_dispute_does_not_close_it(stale):
    """Viva answers, a dispute is recorded by another event, and only then is
    the answer judged."""
    _purchase, card = _bought("viva_wallet")

    outcome = _viva_reads(
        stale,
        meanwhile=lambda purchase: disputes.open_dispute(
            purchase, SALE, read_at=timezone.now()
        ),
    )

    assert (_pays(card), outcome.upper()) == (HELD, "SKIPPED")


def test_an_answer_older_than_the_win_does_not_open_it_again():
    _purchase, card = _bought("viva_wallet")
    _viva_reads("M")

    outcome = _viva_reads(
        "M",
        meanwhile=lambda purchase: disputes.win_dispute(purchase, SALE),
    )

    assert (_pays(card), outcome.upper()) == (50, "SKIPPED")


# ── what staff record ──────────────────────────────────────────────


def _admin() -> Client:
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


def _dialog(purchase: GiftCardPurchase) -> str:
    return reverse(
        "admin:giftcard_giftcardpurchase_close_dispute", args=[purchase.pk]
    )


def _close(purchase, dispute, outcome, reason="No report came") -> list[str]:
    """Staff send the dialog; returns what they are told."""
    response = _admin().post(
        _dialog(purchase),
        {
            "_form_submitted": "true",
            "dispute": dispute.pk,
            "outcome": outcome,
            "reason": reason,
        },
    )
    return [str(message) for message in get_messages(response.wsgi_request)]


@contextmanager
def _says(reading):
    """Stripe, asked for the disputes of the payment."""
    answer = (
        {"side_effect": PaymentStatusUnavailableError("pi_9")}
        if reading is None
        else {"return_value": {} if reading == "NONE" else {"dp_1": reading}}
    )
    with _stripe_keys(), patch(STRIPE_DISPUTES, **answer):
        yield


def _stripe_keys():
    return patch(
        "order.payments.stripe_provider.tenant_credentials",
        SimpleNamespace(stripe_credentials=lambda: CREDENTIALS),
    )


OPEN, WON, LOST = (
    DisputeReading.OPEN,
    DisputeReading.WON,
    DisputeReading.LOST,
)
REFUSED = "Your payment provider says something else about this dispute"
CLOSED = "The dispute is closed."


@pytest.mark.parametrize(
    ("outcome", "provider", "told", "status", "pays", "recorded"),
    [
        ("WON", None, CLOSED, "WON", 50, "UNREADABLE"),
        ("WON", "NONE", CLOSED, "WON", 50, "NONE"),
        ("WON", WON, CLOSED, "WON", 50, "WON"),
        ("WON", OPEN, CLOSED, "WON", 50, "OPEN"),
        ("WON", LOST, REFUSED, "OPEN", HELD, ""),
        ("LOST", None, CLOSED, "LOST", VOID, "UNREADABLE"),
        ("LOST", LOST, CLOSED, "LOST", VOID, "LOST"),
        ("LOST", OPEN, CLOSED, "LOST", VOID, "OPEN"),
        ("LOST", WON, REFUSED, "OPEN", HELD, ""),
        ("LOST", "NONE", REFUSED, "OPEN", HELD, ""),
    ],
)
def test_staff_close_a_dispute_whose_report_never_came(
    outcome, provider, told, status, pays, recorded
):
    purchase, card = _bought()
    disputes.open_dispute(purchase, "dp_1")
    dispute = purchase.disputes.get()

    with _says(provider):
        [message] = _close(purchase, dispute, outcome)

    assert message.startswith(told)
    dispute.refresh_from_db()
    assert (dispute.status, _pays(card), dispute.provider_said) == (
        status,
        pays,
        recorded,
    )


def test_a_loss_staff_record_voids_the_card_and_counts_what_was_spent():
    purchase, card = _bought()
    GiftCardTransaction.objects.create(
        gift_card=card, kind=GiftCardTransactionKind.REDEEM, amount=Decimal(-30)
    )
    disputes.open_dispute(purchase, "dp_1")

    with _says(None):
        _close(purchase, purchase.disputes.get(), "LOST")

    purchase.refresh_from_db()
    card = GiftCard.objects.get(pk=card.pk)
    assert (
        purchase.status,
        purchase.unrecovered_amount,
        card.balance.amount,
        card.status,
    ) == ("CANCELED", Decimal(30), Decimal(0), "DISABLED")


def test_who_closed_it_and_why_is_kept_and_in_the_history():
    purchase, card = _bought()
    disputes.open_dispute(purchase, "dp_1")

    with _says(OPEN):
        _close(purchase, purchase.disputes.get(), "WON", "Bank called Maria")

    dispute = purchase.disputes.get()
    note = "Closed payment dispute dp_1 as WON; the provider said: OPEN"
    entries = LogEntry.objects.filter(change_message__contains=note)
    assert sorted(
        (entry.content_type.model, entry.object_id) for entry in entries
    ) == [("giftcard", str(card.pk)), ("giftcardpurchase", str(purchase.pk))]
    assert {entry.user_id for entry in entries} == {dispute.closed_by_id}
    assert dispute.close_reason == "Bank called Maria"
    assert not LogEntry.objects.filter(change_message__contains="Maria")


def test_the_dialog_shows_what_the_provider_says():
    purchase, _card = _bought()
    disputes.open_dispute(purchase, "dp_1")

    with _says(OPEN):
        page = _admin().get(_dialog(purchase)).content.decode()

    assert "dp_1, your payment provider says: Open" in page


def test_the_purchase_page_offers_it_and_shows_the_disputes():
    purchase, _card = _bought()
    url = reverse("admin:giftcard_giftcardpurchase_change", args=[purchase.pk])
    assert _dialog(purchase) not in _admin().get(url).content.decode()

    disputes.open_dispute(purchase, "dp_shown")

    page = _admin().get(url).content.decode()
    assert _dialog(purchase) in page
    assert "dp_shown" in page


def test_only_the_dispute_named_is_closed():
    purchase, card = _bought()
    disputes.open_dispute(purchase, "dp_1")
    disputes.open_dispute(purchase, "dp_2")

    with _says(None):
        _close(purchase, purchase.disputes.get(dispute_id="dp_1"), "WON")

    assert _standings(purchase) == {"dp_1": "WON", "dp_2": "OPEN"}
    assert _pays(card) == HELD


def test_a_dispute_that_closed_meanwhile_is_not_closed_again():
    purchase, card = _bought()
    disputes.open_dispute(purchase, "dp_1")
    dispute = purchase.disputes.get()

    def lost_meanwhile(_payment_id):
        disputes.lose_dispute(
            GiftCardPurchase.objects.get(pk=purchase.pk), "dp_1"
        )
        return {}

    with _stripe_keys(), patch(STRIPE_DISPUTES, side_effect=lost_meanwhile):
        _close(purchase, dispute, "WON")

    assert _standings(purchase) == {"dp_1": "LOST"}
    assert _pays(card) == VOID


def test_a_dispute_read_before_it_changed_is_refused():
    purchase, _card = _bought()
    disputes.open_dispute(purchase, "dp_1")
    seen = purchase.disputes.get()
    disputes.lose_dispute(purchase, "dp_1")

    with pytest.raises(disputes.GiftCardDisputeError) as refused:
        disputes.close_by_staff(
            seen,
            outcome=disputes.Status.WON,
            reason="x",
            provider_said=DisputeReading.UNREADABLE,
            user=UserAccountFactory(admin=True),
        )

    assert str(refused.value.message) == (
        "This dispute changed meanwhile. Open the dialog again."
    )


@pytest.mark.parametrize(
    ("said", "pays"), [("M", 50), ("F", HELD)], ids=["still open", "ended"]
)
def test_viva_reads_the_sale_as_disputed_after_staff_released_it(said, pays):
    """Staff released the card knowing that Viva still showed the dispute:
    its next event says nothing new. Released with no dispute shown, an open
    one is a new round."""
    purchase, card = _bought("viva_wallet")
    _viva_reads("M")
    sale = retrieve_transaction(orderCode=int(CODE), statusId=said, amount=50.0)
    with FakeVivaApi(retrieve=(200, sale)):
        assert _close(purchase, purchase.disputes.get(), "WON") == [CLOSED]
    assert _pays(card) == 50

    _viva_reads("M")

    assert _pays(card) == pays


@pytest.mark.parametrize("since", ["F", "R", "MW"])
def test_a_round_after_viva_agreed_with_staff_holds_the_card_again(since):
    """Staff released it while Viva read it open; Viva then agreed, so open
    again is news, and staff are told."""
    purchase, card = _bought("viva_wallet")
    _viva_reads("M")
    sale = retrieve_transaction(orderCode=int(CODE), statusId="M", amount=50.0)
    with FakeVivaApi(retrieve=(200, sale)):
        assert _close(purchase, purchase.disputes.get(), "WON") == [CLOSED]
    _viva_reads(since)
    assert _pays(card) == 50
    mail.outbox.clear()

    _viva_reads("M")

    assert (_pays(card), len(mail.outbox)) == (HELD, 1)


def test_an_answer_older_than_staffs_closing_is_no_agreement():
    purchase, card = _bought("viva_wallet")
    _viva_reads("M")
    dispute = purchase.disputes.get()

    def staff_close(_purchase):
        disputes.close_by_staff(
            dispute,
            outcome=disputes.Status.WON,
            reason="x",
            provider_said=DisputeReading.OPEN,
            user=UserAccountFactory(admin=True),
        )

    _viva_reads("F", meanwhile=staff_close)
    _viva_reads("M")

    assert _pays(card) == 50


def test_a_loss_the_provider_reports_replaces_the_win_staff_recorded():
    """The card is voided, and the row no longer names staff for it: a win
    after that is not told as their mistake."""
    purchase, card = _bought()
    disputes.open_dispute(purchase, "dp_1")
    with _says(OPEN):
        _close(purchase, purchase.disputes.get(), "WON")
    purchase.refresh_from_db()

    disputes.lose_dispute(purchase, "dp_1")

    dispute = purchase.disputes.get()
    assert (
        _pays(card),
        dispute.status,
        dispute.closed_by_id,
        dispute.close_reason,
        dispute.provider_said,
    ) == (VOID, "LOST", None, "", "")
    mail.outbox.clear()
    disputes.win_dispute(purchase, "dp_1")
    assert mail.outbox == []


def test_a_loss_the_provider_confirms_keeps_who_recorded_it():
    purchase, _card = _bought()
    disputes.open_dispute(purchase, "dp_1")
    with _says(None):
        _close(purchase, purchase.disputes.get(), "LOST", "Bank letter")
    closed_by = purchase.disputes.get().closed_by_id
    purchase.refresh_from_db()

    disputes.lose_dispute(purchase, "dp_1")

    dispute = purchase.disputes.get()
    assert closed_by is not None
    assert (dispute.closed_by_id, dispute.close_reason) == (
        closed_by,
        "Bank letter",
    )


def test_a_win_the_provider_reports_after_staff_recorded_a_loss_is_told_once():
    purchase, card = _bought()
    disputes.open_dispute(purchase, "dp_1")
    with _says(None):
        _close(purchase, purchase.disputes.get(), "LOST")
    mail.outbox.clear()

    for _delivery in range(2):
        purchase.refresh_from_db()
        assert disputes.win_dispute(purchase, "dp_1") is False

    [alert] = mail.outbox
    assert alert.subject.endswith("Gift card dispute won after all")
    assert "The card stays voided: refund the buyer" in alert.body
    assert (_standings(purchase), _pays(card)) == ({"dp_1": "LOST"}, VOID)


@pytest.mark.parametrize("may", [True, False])
def test_the_action_is_for_whoever_may_refund_an_order(may):
    """And only while a dispute is open."""
    purchase, _card = _bought()
    request = RequestFactory().get("/")
    request.user = SimpleNamespace(
        has_perm=lambda name: may and name == "order.change_order"
    )
    page = GiftCardPurchaseAdmin(GiftCardPurchase, None)
    assert page.has_close_dispute_permission(request, purchase.pk) is False

    disputes.open_dispute(purchase, "dp_1")

    assert page.has_close_dispute_permission(request, purchase.pk) is may
    assert page.has_close_dispute_permission(request) is False


# ── the query of the runbook ───────────────────────────────────────


def test_the_rollout_query_lists_what_an_old_pod_left(capsys):
    """Run as ``docs/order/withdrawal.md`` §7.6 has it, on this store."""
    document = (settings.BASE_DIR / "docs/order/withdrawal.md").read_text()
    query = document.split("applies `giftcard 0017`")[1]
    query = query.split("```python\n")[1].split("```")[0]
    no_row, left_open, right, lost_one = (_bought()[0] for _ in range(4))
    GiftCardPurchase.objects.filter(pk=no_row.pk).update(dispute_status="OPEN")
    for purchase in (left_open, right, lost_one):
        disputes.open_dispute(purchase, "dp_1")
    GiftCardPurchase.objects.filter(pk=left_open.pk).update(
        dispute_status="WON"
    )
    disputes.open_dispute(lost_one, "dp_2")
    disputes.lose_dispute(lost_one, "dp_1")

    store = connection.schema_name
    with patch("tenant.models.Tenant.objects") as tenants:
        tenants.stores.return_value = [SimpleNamespace(schema_name=store)]
        exec(query, {})  # noqa: S102

    assert capsys.readouterr().out.splitlines() == [
        f"no row {store} {no_row.pk}",
        f"row left open {store} {left_open.pk}",
        f"row left open {store} {lost_one.pk}",
    ]


# ── what the providers are asked ───────────────────────────────────


def test_stripes_statuses():
    listed = [
        SimpleNamespace(id=f"dp_{status}", status=status)
        for status in (
            "needs_response",
            "under_review",
            "warning_needs_response",
            "warning_under_review",
            "lost",
            "won",
            "warning_closed",
            "prevented",
        )
    ]
    with (
        _stripe_keys(),
        patch.object(StripePaymentProvider, "_client") as client,
    ):
        asked = client.return_value.v1.disputes.list
        asked.return_value.auto_paging_iter.return_value = iter(listed)
        read = StripePaymentProvider().read_disputes("pi_9")
        asked.side_effect = stripe.APIConnectionError("down")
        with pytest.raises(PaymentStatusUnavailableError):
            StripePaymentProvider().read_disputes("pi_9")

    assert [reading.value for reading in read.values()] == [
        *["OPEN"] * 4,
        "LOST",
        *["WON"] * 3,
    ]
    assert asked.call_args.args == ({"payment_intent": "pi_9", "limit": 100},)


def test_a_store_without_its_providers_keys_cannot_ask():
    purchase, _card = _bought()
    disputes.open_dispute(purchase, "dp_1")

    said = disputes.read_from_provider(purchase.disputes.get())

    assert said is DisputeReading.UNREADABLE
