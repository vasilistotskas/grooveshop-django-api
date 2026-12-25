"""An address that keeps refusing a gift card's email: the daily sweep stops
after three refusals and the store's staff are told, once
(``giftcard.delivery``)."""

from __future__ import annotations

import smtplib
from unittest.mock import patch

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from emails import optout, send
from emails.events import process
from emails.models import EmailLog, EmailSuppression
from emails.status import Status
from giftcard.enum import GiftCardSource
from giftcard.factories import GiftCardFactory, GiftCardPurchaseFactory
from giftcard.models import GiftCard
from giftcard.services import GiftCardService
from giftcard.tasks import (
    deliver_gift_card_email,
    deliver_scheduled_gift_cards,
)
from tests.utils.admin_forms import submit_change_page
from tests.utils.emails import fails_for, resend_answered
from tests.utils.gift_card_story import STORE
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("money_store"),
]

FRIEND, RIGHT = "freind@example.com", "friend@example.com"
ALWAYS = 99


def _paid(**purchase) -> GiftCard:
    """A paid card whose own delivery task was lost, so only sweeps send it."""
    with patch("giftcard.services.dispatch_on_commit"):
        card = GiftCardService.complete_purchase(
            GiftCardPurchaseFactory(recipient_email=FRIEND, **purchase)
        )
    assert card is not None
    return card


def _refused(code: int = 550) -> smtplib.SMTPRecipientsRefused:
    return smtplib.SMTPRecipientsRefused({FRIEND: (code, b"no such user")})


def _attempts() -> int:
    return EmailLog.objects.filter(type_key="giftcard.delivery").count()


def _alerts() -> list:
    return [
        message
        for message in mail.outbox
        if message.to == [STORE] and "did not reach" in message.subject
    ]


def _sent_to(address: str) -> int:
    return [message.to for message in mail.outbox].count([address])


def _sweep(times: int = 1) -> None:
    for _day in range(times):
        deliver_scheduled_gift_cards.run()


def _refusals(card: GiftCard) -> int:
    card.refresh_from_db()
    return card.delivery_refusals


def _suppress(address: str) -> None:
    EmailSuppression.objects.create(
        address_hash=optout.address_hash(address),
        reason=EmailSuppression.Reason.HARD_BOUNCE,
        scope=EmailSuppression.Scope.ALL,
        team=EmailSuppression.Team.OWN,
        held_since=timezone.now(),
    )


def _report(kind: str, **data) -> None:
    """Resend's event about the last attempt it accepted."""
    log = EmailLog.objects.filter(type_key="giftcard.delivery").latest("pk")
    process(
        f"evt-{log.pk}-{kind}",
        {
            "type": kind,
            "created_at": timezone.now().isoformat(),
            "data": {
                "email_id": str(log.uuid),
                "tags": {"schema": "money_store", "log": str(log.uuid)},
                **data,
            },
        },
        team=EmailSuppression.Team.OWN,
    )


def _bounce() -> None:
    _report("email.bounced", bounce={"type": "Permanent"})


def _staff() -> Client:
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


def _correct(card: GiftCard, address: str) -> None:
    response = submit_change_page(
        _staff(),
        reverse("admin:giftcard_giftcard_change", args=[card.pk]),
        recipient_email=address,
    )
    assert response.status_code == 302, response.context["errors"]


def _resend(card: GiftCard) -> None:
    _staff().post(
        reverse("admin:giftcard_giftcard_resend_delivery", args=[card.pk]),
        {"_form_submitted": "true"},
    )


def _three_refusals() -> GiftCard:
    card = _paid()
    with fails_for(FRIEND, _refused(), times=3):
        _sweep(3)
    assert (_refusals(card), len(_alerts())) == (3, 1)
    mail.outbox.clear()
    return card


def test_a_refused_address_is_told_once_and_then_left_alone():
    card = _paid()

    with fails_for(FRIEND, _refused(), times=ALWAYS):
        _sweep(2)
        assert _alerts() == []
        _sweep(3)

    assert _attempts() == 3
    [alert] = _alerts()
    assert f"gift card number {card.pk} did not reach" in alert.body
    assert f"purchase number {card.purchase_id}." in alert.body
    assert f"Recipient Email: {FRIEND}\n" in alert.body
    assert "The recipient's mail server refuses the address." in alert.body
    assert f"/admin/giftcard/giftcard/{card.pk}/change/" in alert.body
    [(html, _type)] = alert.alternatives
    assert card.code not in alert.body + html + alert.subject
    assert _refusals(card) == 3
    assert card.delivered_at is None


def test_a_suppressed_address_the_same():
    card = _paid()
    _suppress(FRIEND)

    _sweep(5)

    assert _attempts() == 3
    [alert] = _alerts()
    assert "The address is blocked" in alert.body
    assert "contact support" in alert.body
    assert _refusals(card) == 3


def test_a_bounce_reported_later_undoes_the_delivery():
    """Resend takes the mail first; the refusal comes as an event, and the
    address is suppressed from then on."""
    card = _paid()
    _sweep()
    card.refresh_from_db()
    assert card.delivered_at is not None

    _bounce()

    assert _refusals(card) == 1
    assert card.delivered_at is None
    _sweep(5)
    assert _sent_to(FRIEND) == 1
    assert _attempts() == 3
    assert len(_alerts()) == 1


def test_an_address_the_provider_holds_counts_too():
    card = _paid()
    _sweep()

    _report("email.suppressed", suppressed={"type": "OnAccountSuppressionList"})

    assert _refusals(card) == 1
    assert card.delivered_at is None


@pytest.mark.parametrize(
    ("kind", "data"),
    [
        ("email.complained", {}),
        ("email.bounced", {"bounce": {"type": "Transient"}}),
        ("email.delivered", {}),
    ],
    ids=["spam complaint", "transient bounce", "delivered"],
)
def test_an_event_that_is_no_refusal_changes_nothing(kind, data):
    card = _paid()
    _sweep()

    _report(kind, **data)

    assert _refusals(card) == 0
    assert card.delivered_at is not None


def test_a_mail_the_provider_could_not_send_goes_out_with_the_next_sweep():
    """Its quota for one: no refusal of the address, however often. Staff are
    told once, at the third."""
    card = _paid()

    told = []
    for day in range(1, 5):
        _sweep()
        assert _sent_to(FRIEND) == day
        _report("email.failed", failed={"reason": "reached_daily_quota"})
        assert (_refusals(card), card.delivered_at) == (0, None)
        told.append(len(_alerts()))
    assert (told, card.delivery_failures) == ([0, 0, 1, 1], 4)
    _sweep(2)

    assert _sent_to(FRIEND) == 5
    assert card.delivered_at is None
    card.refresh_from_db()
    assert card.delivered_at is not None
    [alert] = _alerts()
    assert "The email provider could not send the email." in alert.body
    assert "The store tries again every morning." in alert.body
    assert "The store does not try again by itself." not in alert.body


def test_staff_are_told_of_their_own_card_the_provider_could_not_send():
    """No sweep sends it again."""
    card = GiftCardFactory(recipient_email=FRIEND, source=GiftCardSource.ADMIN)
    _resend(card)

    _report("email.failed", failed={"reason": "reached_daily_quota"})

    [alert] = _alerts()
    assert "The email provider could not send the email." in alert.body
    assert "The store does not try again by itself." in alert.body
    assert _refusals(card) == 0


def test_the_resend_starts_the_count_of_failures_again():
    card = _paid()
    for _day in range(2):
        _sweep()
        _report("email.failed", failed={"reason": "reached_daily_quota"})

    _resend(card)
    _report("email.failed", failed={"reason": "reached_daily_quota"})

    card.refresh_from_db()
    assert (card.delivery_failures, _alerts()) == (1, [])


def test_a_mail_the_provider_does_not_accept_is_counted_and_told():
    card = _paid()

    with fails_for(FRIEND, resend_answered(422), times=ALWAYS):
        _sweep(5)

    assert _attempts() == 3
    [alert] = _alerts()
    assert "The email provider did not accept the email." in alert.body
    assert "contact support" in alert.body
    assert _refusals(card) == 3


def test_a_bounce_that_beats_the_sends_own_answer_is_kept():
    card = _paid()

    def bounced_at_once(*args, **kwargs):
        sent = send.send_email(*args, **kwargs)
        _bounce()
        return sent

    with patch("giftcard.tasks.send_email", side_effect=bounced_at_once):
        result = deliver_gift_card_email.run(card.pk)

    assert result == {"status": "skipped", "reason": "refused"}
    assert _refusals(card) == 1
    assert card.delivered_at is None


def test_a_copy_of_the_task_after_the_bounce_sends_nothing():
    """The broker delivers the message again: the same attempt."""
    card = _paid()
    task_id = "11111111-1111-4111-8111-111111111111"
    deliver_gift_card_email.apply(args=[card.pk], task_id=task_id)
    _bounce()

    again = deliver_gift_card_email.apply(args=[card.pk], task_id=task_id)

    assert again.result == {"status": "skipped", "reason": "already_refused"}
    assert _refusals(card) == 1
    assert card.delivered_at is None
    assert _attempts() == 1


@pytest.mark.parametrize("again", [False, True], ids=["once", "event twice"])
def test_each_attempt_is_counted_once(again):
    card = _paid()
    _sweep()
    _bounce()
    if again:
        # Another event about the same mail.
        _report(
            "email.suppressed", suppressed={"type": "OnAccountSuppressionList"}
        )

    assert _refusals(card) == 1


@pytest.mark.parametrize("known", ["refused", "bounced"])
def test_the_corrected_address_is_sent_by_the_next_sweep_once(known):
    if known == "refused":
        card = _three_refusals()
    else:
        card = _paid()
        _sweep()
        _bounce()
        _sweep(2)
        mail.outbox.clear()

    _correct(card, RIGHT)
    _sweep(2)

    assert (_sent_to(RIGHT), _sent_to(FRIEND)) == (1, 0)
    assert _refusals(card) == 0
    assert card.delivered_at is not None


def test_a_save_that_keeps_the_address_does_not_start_again():
    card = _three_refusals()

    _correct(card, FRIEND)
    _sweep()

    assert _refusals(card) == 3
    assert _attempts() == 3


def test_the_resend_tries_again_and_a_new_round_is_told_again():
    card = _three_refusals()

    with fails_for(FRIEND, _refused(), times=ALWAYS):
        _resend(card)
        assert (_refusals(card), _alerts()) == (1, [])
        _sweep(5)

    assert _attempts() == 6
    assert len(_alerts()) == 1


def test_a_card_staff_sent_themselves_is_told_at_the_first_refusal():
    """No sweep sends it, so nothing would try again."""
    card = GiftCardFactory(recipient_email=FRIEND, source=GiftCardSource.ADMIN)

    with fails_for(FRIEND, _refused(), times=ALWAYS):
        _resend(card)
        _sweep(2)

    [alert] = _alerts()
    assert "gift card purchase number" not in alert.body
    assert _attempts() == 1


@pytest.mark.parametrize(
    "error",
    [
        _refused(450),
        smtplib.SMTPDataError(554, b"rejected"),
        ConnectionRefusedError(),
        resend_answered(403),
        resend_answered(500),
    ],
    ids=["try later", "the message refused", "server down", "key", "outage"],
)
def test_what_is_not_the_addresss_fault_is_not_counted(error):
    card = _paid()

    with (
        fails_for(FRIEND, error, times=1),
        pytest.raises(type(error)),
    ):
        deliver_gift_card_email.run(card.pk)

    assert _refusals(card) == 0
    _sweep()
    assert _sent_to(FRIEND) == 1


def test_gift_cards_off_are_not_counted():
    card = _paid()
    switch_store_settings(GIFT_CARDS_ENABLED=False)

    for _attempt in range(4):
        assert deliver_gift_card_email.run(card.pk)["status"] == "skipped"

    assert _refusals(card) == 0
    switch_store_settings(GIFT_CARDS_ENABLED=True)
    _sweep()
    assert _sent_to(FRIEND) == 1


def test_nothing_is_told_of_a_card_corrected_before_the_alert_ran():
    card = _paid()
    with (
        fails_for(FRIEND, _refused(), times=ALWAYS),
        patch("giftcard.delivery.tenant_celery.dispatch_on_commit") as queued,
    ):
        _sweep(3)
    [(task, args)] = [call.args for call in queued.call_args_list]
    _correct(card, RIGHT)

    assert task.run(*args) is False
    assert _alerts() == []


def test_the_admin_page_shows_the_refused_attempts():
    card = _three_refusals()

    page = (
        _staff()
        .get(reverse("admin:giftcard_giftcard_change", args=[card.pk]))
        .content.decode()
    )

    assert "Refused delivery attempts" in page
    assert GiftCard.objects.get(pk=card.pk).delivery_refusals == 3
    assert Status.SENT not in set(
        EmailLog.objects.filter(type_key="giftcard.delivery").values_list(
            "status", flat=True
        )
    )
