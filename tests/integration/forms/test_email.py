"""What the store is mailed about an answer, and how often."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core import mail
from django.utils import timezone

from forms.factories import FormAnswerFactory
from forms.models import FormAnswer, FormAnswersNotice
from forms.tasks import send_form_answer_email
from tenant.models import Tenant
from tests.integration.forms.conftest import body, quote_page, send
from tests.utils.mail import multipart_email

pytestmark = pytest.mark.django_db

INBOX = "shop@store.test"


@pytest.fixture
def version(release, tenant):
    Tenant.objects.filter(pk=tenant.pk).update(
        contact_email=INBOX, owner_email=INBOX
    )
    number = release(quote_page())
    mail.outbox.clear()
    return number


def test_the_store_reads_the_answer_and_replies_to_the_visitor(version):
    send(body(version))

    (message,) = mail.outbox
    assert message.to == [INBOX]
    assert message.reply_to == ["maria@example.com"]
    assert "Quote request" in message.subject
    answer = FormAnswer.objects.get()
    assert f"/forms/formanswer/{answer.pk}/change/" in message.body
    for text in ("Your name", "Maria P.", "A repair"):
        assert text in message.body
    assert answer.emailed is True


def test_what_a_visitor_types_is_text_in_the_mail(version):
    send(
        body(
            version,
            values={"full_name": "<script>x</script>\r\nBcc: a@example.com"},
        )
    )

    (message,) = mail.outbox
    ((html, _type),) = multipart_email(message).alternatives
    assert "<script>x" not in html
    assert "&lt;script&gt;x" in html
    assert message.bcc == []
    assert message.reply_to == []


def test_suspected_spam_is_not_mailed(version):
    send(body(version, trap="x"))

    assert mail.outbox == []
    assert FormAnswer.objects.get().emailed is False


def test_a_flood_is_a_few_emails_and_the_last_says_so(version, settings):
    settings.FORM_ANSWER_EMAILS_PER_HOUR = 2

    for _each in range(4):
        assert send(body(version)).status_code == 201

    assert FormAnswer.objects.count() == 4
    assert len(mail.outbox) == 2
    first, last = mail.outbox
    assert "2 email" not in first.body
    assert "2 email" in last.body


def test_the_next_hour_is_mailed_again(version, settings):
    settings.FORM_ANSWER_EMAILS_PER_HOUR = 1
    send(body(version))
    FormAnswer.objects.update(created_at=timezone.now() - timedelta(minutes=61))

    send(body(version))

    assert len(mail.outbox) == 2


def test_an_answer_deleted_meanwhile_is_not_mailed(tenant):
    answer = FormAnswerFactory()
    answer_id = answer.pk
    answer.delete()

    assert send_form_answer_email.run(answer_id, False) is False
    assert mail.outbox == []


class TestLittleRoomLeft:
    """The store is told at four of five (80%), before any form refuses."""

    @pytest.fixture(autouse=True)
    def place_for_five(self, settings):
        settings.FORM_ANSWERS_MAX_KEPT = 5
        settings.FORM_ANSWER_EMAILS_PER_HOUR = 0

    @staticmethod
    def _keep(count: int, **fields) -> None:
        for _each in range(count):
            FormAnswerFactory(**fields)

    @staticmethod
    def _subjects() -> list[str]:
        return [
            "full" if "take no more" in message.subject else "nearly"
            for message in mail.outbox
        ]

    @staticmethod
    def _make_room(count: int = 1) -> None:
        oldest = FormAnswer.objects.order_by("pk")[:count]
        FormAnswer.objects.filter(pk__in=[each.pk for each in oldest]).delete()

    @staticmethod
    def _a_week_later() -> None:
        notices = FormAnswersNotice.objects.exclude(told_at=None)
        notices.update(told_at=timezone.now() - timedelta(days=7))

    @pytest.fixture(autouse=True)
    def in_english(self, tenant):
        Tenant.objects.filter(pk=tenant.pk).update(default_locale="en")

    def test_once_at_the_mark_and_once_when_it_is_full(self, version):
        self._keep(2)
        for status, told in (
            (201, []),
            (201, ["nearly"]),
            (201, ["nearly", "full"]),
            (503, ["nearly", "full"]),
            (503, ["nearly", "full"]),
        ):
            assert send(body(version)).status_code == status
            assert self._subjects() == told

        assert mail.outbox[0].to == [INBOX]
        assert "/forms/formanswer/" in mail.outbox[0].body

    def test_one_out_and_one_in_is_no_storm(self, version):
        self._keep(3)
        for _each in range(4):
            send(body(version))
            self._make_room()

        assert self._subjects() == ["nearly"]

    def test_the_mark_passed_again_later_tells_it_again(self, version):
        self._keep(3)
        send(body(version))
        self._make_room()
        self._a_week_later()

        send(body(version))

        assert self._subjects() == ["nearly", "nearly"]

    def test_staying_above_it_does_not(self, version):
        self._keep(3)
        send(body(version))
        self._a_week_later()

        send(body(version))

        assert self._subjects() == ["nearly", "full"]
        self._a_week_later()

        assert send(body(version)).status_code == 503

        assert self._subjects() == ["nearly", "full"]

    def test_full_again_too_soon_is_told_when_the_week_is_over(self, version):
        """No answer is kept then: the refusal has to carry it."""
        self._keep(4)
        send(body(version))
        self._make_room()
        send(body(version))
        assert send(body(version)).status_code == 503
        assert self._subjects() == ["full"]
        self._a_week_later()

        for _each in range(2):
            assert send(body(version)).status_code == 503

        assert self._subjects() == ["full", "full"]

    def test_suspected_spam_fills_no_place(self, version):
        self._keep(3, suspected_spam=True)
        self._keep(2)

        send(body(version, trap="x"))
        send(body(version))

        assert mail.outbox == []
