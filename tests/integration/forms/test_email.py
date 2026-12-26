"""What the store is mailed about an answer, and how often."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core import mail
from django.utils import timezone

from emails.models import EmailLog
from emails.status import Status
from forms.factories import FormAnswerFactory
from forms.models import FormAnswer
from forms.tasks import send_form_answer_email
from tenant.models import Tenant
from tests.integration.forms.conftest import body, quote_page, send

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
    ((html, _type),) = message.alternatives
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

    def test_the_answer_that_passes_the_mark_tells_it_once(self, version):
        self._keep(2)
        for told in (0, 1, 1):
            assert send(body(version)).status_code == 201
            assert len(mail.outbox) == told

        (message,) = mail.outbox
        assert message.to == [INBOX]
        assert "4" in message.body
        assert "5" in message.body
        assert "/forms/formanswer/" in message.body

    def test_a_store_that_makes_room_is_not_told_again_at_once(self, version):
        self._keep(3)
        send(body(version))
        FormAnswer.objects.order_by("pk").first().delete()

        send(body(version))

        assert len(mail.outbox) == 1

    def test_a_month_later_it_is(self, version):
        self._keep(3)
        send(body(version))
        EmailLog.objects.update(created_at=timezone.now() - timedelta(days=31))
        FormAnswer.objects.order_by("pk").first().delete()

        send(body(version))

        assert len(mail.outbox) == 2

    def test_a_test_send_is_no_notice(self, version):
        self._keep(3)
        EmailLog.objects.create(
            type_key="team.form_answers_nearly_full",
            status=Status.SENT,
            is_test=True,
        )

        send(body(version))

        assert len(mail.outbox) == 1

    def test_suspected_spam_fills_no_place(self, version):
        self._keep(3, suspected_spam=True)
        self._keep(2)

        send(body(version, trap="x"))
        send(body(version))

        assert mail.outbox == []
