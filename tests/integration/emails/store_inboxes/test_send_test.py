"""The store profile's test of its alert addresses (django#1130): offered
only while an address has no hold for every email, sent through the real
transport as the staff member's test, and a refusal of the address held
again like a bounce, while a refusal of our own credentials holds nothing."""

from __future__ import annotations

import smtplib
from unittest import mock

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.urls import reverse

from emails import optout
from emails.emails import CHECK_KEY
from emails.models import EmailLog, EmailSuppression
from emails.send import Status
from tenant.enum import TenantMembershipRole
from tests.integration.emails.conftest import STORE_INBOX
from tests.integration.texts.conftest import staff_client
from tests.utils.store_inboxes import (
    PLATFORM_OPERATOR,
    notices,
    platform_notices,
    resend_answer,
    suppressed_row,
)

pytestmark = pytest.mark.django_db

DIALOG = {"_form_submitted": "true"}
#: The store's other inbox (``Tenant.owner_email`` of ``store_tenant``).
OTHER_INBOX = "owner-emails-store@example.com"


def _url(tenant) -> str:
    return reverse("admin:tenant_tenant_send_inbox_test", args=[tenant.pk])


def _refusing(address: str, error: Exception):
    """The mail server raises *error* for a message to *address*."""
    send = EmailMultiAlternatives.send

    def refuse(message, fail_silently=False):
        if message.to == [address]:
            raise error
        return send(message, fail_silently)

    return mock.patch.object(
        EmailMultiAlternatives, "send", autospec=True, side_effect=refuse
    )


def _messages(response) -> list[str]:
    return [str(m) for m in get_messages(response.wsgi_request)]


def _checks() -> list[list[str]]:
    return [m.to for m in mail.outbox if "[Test]" in m.subject]


class TestSendTest:
    def test_each_unheld_address_gets_the_check_as_a_test(self, tenant):
        client, user = staff_client(tenant)
        suppressed_row()

        response = client.post(_url(tenant), DIALOG)

        assert response.status_code == 200
        assert _checks() == [[OTHER_INBOX]]
        [row] = EmailLog.objects.filter(type_key=CHECK_KEY)
        assert (row.status, row.is_test, row.triggered_by_staff_id) == (
            Status.SENT,
            True,
            user.pk,
        )
        assert row.recipient_hash == optout.address_hash(OTHER_INBOX)
        assert _messages(response) == [
            (
                "A test email was sent to o***@e***.com. If it does not arrive, "
                "check the mailbox's spam folder and the email log."
            )
        ]

    def test_it_is_offered_only_while_an_address_is_unheld(self, tenant):
        client, _ = staff_client(tenant)
        page = reverse("admin:tenant_tenant_change", args=[tenant.pk])
        assert _url(tenant) in client.get(page).content.decode()

        suppressed_row()
        suppressed_row(OTHER_INBOX)

        assert _url(tenant) not in client.get(page).content.decode()
        assert client.post(_url(tenant), DIALOG).status_code == 403
        assert mail.outbox == []

    def test_staff_who_may_not_change_the_store_get_no_test(self, tenant):
        client, _ = staff_client(tenant, role=TenantMembershipRole.STAFF)

        assert client.post(_url(tenant), DIALOG).status_code == 403
        assert mail.outbox == []

    def test_it_spends_one_test_of_the_hour(self, tenant, settings):
        settings.EMAIL_TEST_SENDS_PER_HOUR = 1
        client, _ = staff_client(tenant)

        sent = _messages(client.post(_url(tenant), DIALOG))
        response = client.post(_url(tenant), DIALOG)

        assert _checks() == [[STORE_INBOX], [OTHER_INBOX]]
        # The first answer's messages wait in the session until a page
        # shows them, so the second answer carries them too.
        assert len(sent) == 2
        assert _messages(response) == [
            *sent,
            "You have used all your test emails for this hour. Try again later.",
        ]

    def test_a_refused_address_is_held_and_everyone_told(self, tenant, owner):
        client, _ = staff_client(tenant)
        refused = smtplib.SMTPRecipientsRefused(
            {STORE_INBOX: (550, b"no such user")}
        )

        with _refusing(STORE_INBOX, refused):
            response = client.post(_url(tenant), DIALOG)

        [hold] = EmailSuppression.objects.all()
        failed = EmailLog.objects.get(type_key=CHECK_KEY, status=Status.FAILED)
        assert (
            hold.address_hash,
            hold.team,
            hold.scope,
            hold.reason,
            hold.source_log_id,
        ) == (
            optout.address_hash(STORE_INBOX),
            EmailSuppression.Team.NONE,
            EmailSuppression.Scope.ALL,
            EmailSuppression.Reason.HARD_BOUNCE,
            failed.pk,
        )
        assert [m.to for m in platform_notices()] == [[PLATFORM_OPERATOR]]
        assert len(notices()) == 1
        assert _messages(response)[0] == (
            "The mail server refused o***@s***.test, so it is suppressed now "
            "and the platform has been told. The email log has the reason."
        )

    def test_the_hold_is_from_this_tests_own_row(self, tenant, owner):
        """Another staff member's test of the address fails at the same
        time (its row written after this one's, so newer): the hold this
        refusal writes names this test's row, the one with its reason."""
        client, _ = staff_client(tenant)
        key = optout.address_hash(STORE_INBOX)
        send = EmailMultiAlternatives.send

        def refuse(message, fail_silently=False):
            if message.to != [STORE_INBOX]:
                return send(message, fail_silently)
            EmailLog.objects.create(
                type_key=CHECK_KEY,
                is_test=True,
                status=Status.FAILED,
                recipient_hash=key,
                recipient_masked="o***@s***.test",
                subject="[Test] another staff member's test",
                error="SMTPAuthenticationError 535",
            )
            raise smtplib.SMTPRecipientsRefused(
                {STORE_INBOX: (550, b"no such user")}
            )

        with mock.patch.object(
            EmailMultiAlternatives, "send", autospec=True, side_effect=refuse
        ):
            client.post(_url(tenant), DIALOG)

        [hold] = EmailSuppression.objects.all()
        own = EmailLog.objects.get(
            type_key=CHECK_KEY, error__startswith="SMTPRecipientsRefused"
        )
        assert hold.source_log_id == own.pk

    @pytest.mark.parametrize(
        "error",
        [
            smtplib.SMTPAuthenticationError(535, b"bad credentials"),
            smtplib.SMTPSenderRefused(550, b"no", "noreply@platform.test"),
            smtplib.SMTPRecipientsRefused({STORE_INBOX: (451, b"later")}),
        ],
        ids=["credentials", "sender", "for-now"],
    )
    def test_a_failure_not_about_the_address_holds_nothing(self, tenant, error):
        client, _ = staff_client(tenant)

        with _refusing(STORE_INBOX, error):
            client.post(_url(tenant), DIALOG)

        assert not EmailSuppression.objects.exists()
        assert platform_notices() == []

    def test_our_credentials_are_reported_as_the_sending_setup(self, tenant):
        client, _ = staff_client(tenant)
        refused = smtplib.SMTPAuthenticationError(535, b"bad credentials")

        with _refusing(STORE_INBOX, refused):
            response = client.post(_url(tenant), DIALOG)

        assert _messages(response)[0] == (
            "The test to o***@s***.test was not sent: the platform's email "
            "service refused its own sending setup, which says nothing "
            "about the address. Contact support."
        )

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_resend_key_refused_holds_nothing(self, tenant, settings, status):
        settings.EMAIL_TRANSPORT = "resend"
        settings.RESEND_API_KEY = "re_platform_key"
        client, _ = staff_client(tenant)

        with mock.patch(
            "emails.resend.requests.post",
            return_value=resend_answer(status, {"name": "restricted_api_key"}),
        ):
            response = client.post(_url(tenant), DIALOG)

        assert not EmailSuppression.objects.exists()
        assert "refused its own sending setup" in _messages(response)[0]
