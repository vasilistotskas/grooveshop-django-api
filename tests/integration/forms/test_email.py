"""What the store is mailed about an answer, and how often."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core import mail
from django.utils import timezone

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
