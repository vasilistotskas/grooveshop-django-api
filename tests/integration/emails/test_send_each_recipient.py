"""A mail to several recipients tries each one before it raises
(django#1161): a store's staff mail goes to its contact address and its
owner address, and one refused or unreachable mailbox never keeps it from
the other. The first failure a mail task retries is raised over the others
(a refusal for good, a ``ValueError``), so the task retries it and its copy
sends only to those not sent yet (``emails.log.delivering``); a single
recipient's failure is raised as it was."""

from __future__ import annotations

import smtplib
from unittest import mock

import pytest
from celery.exceptions import Retry
from django.core import mail
from django.core.mail import EmailMultiAlternatives

from contact.factories import ContactFactory
from contact.tasks import send_contact_notification_email_task
from emails import optout
from emails.models import EmailLog
from emails.send import send_email
from emails.status import Status
from tests.integration.emails.conftest import STORE_INBOX
from tests.utils.celery import retry_signature
from tests.utils.dispatch import apply_in
from tests.utils.emails import fails_for

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("open_email_gates"),
]

#: The store's owner address, after its contact address (``STORE_INBOX``)
#: in ``recipients.STORE_INBOX_FIELDS``.
OWNER_INBOX = "boss@store.test"
#: A real store staff type (``staff_email``: ``store_operators``).
STAFF_TYPE = "team.contact_message"


def _refused(address: str) -> smtplib.SMTPRecipientsRefused:
    return smtplib.SMTPRecipientsRefused({address: (550, b"no such user")})


@pytest.fixture
def contact(tenant):
    contact = ContactFactory()
    mail.outbox.clear()
    return contact


def _owner_email(tenant, address: str) -> None:
    type(tenant).objects.filter(pk=tenant.pk).update(owner_email=address)
    tenant.owner_email = address


def _sent_to() -> list[list[str]]:
    return [message.to for message in mail.outbox]


def _rows() -> list[tuple[str, str]]:
    return list(
        EmailLog.objects.filter(type_key=STAFF_TYPE)
        .order_by("pk")
        .values_list("recipient_hash", "status")
    )


class TestTwoInboxes:
    @pytest.fixture(autouse=True)
    def _two(self, tenant):
        _owner_email(tenant, OWNER_INBOX)

    def test_a_refused_first_inbox_does_not_keep_it_from_the_second(
        self, contact
    ):
        with (
            fails_for(STORE_INBOX, _refused(STORE_INBOX), times=1),
            pytest.raises(smtplib.SMTPRecipientsRefused),
        ):
            send_email(STAFF_TYPE, contact)

        assert _sent_to() == [[OWNER_INBOX]]
        assert _rows() == [
            (optout.address_hash(STORE_INBOX), Status.FAILED),
            (optout.address_hash(OWNER_INBOX), Status.SENT),
        ]

    def test_the_retry_of_a_transient_failure_sends_to_that_inbox_alone(
        self, tenant, contact
    ):
        with (
            fails_for(STORE_INBOX, ConnectionError("down"), times=1),
            pytest.raises(Retry) as retried,
        ):
            apply_in(
                tenant,
                send_contact_notification_email_task,
                [contact.pk],
                task_id="contact",
            )
        assert _sent_to() == [[OWNER_INBOX]]

        retry = apply_in(
            tenant,
            send_contact_notification_email_task,
            retry_signature(retried.value).args,
            task_id="contact",
        )

        assert retry.get() is True
        assert _sent_to() == [[OWNER_INBOX], [STORE_INBOX]]
        assert _rows() == [
            (optout.address_hash(STORE_INBOX), Status.SENT),
            (optout.address_hash(OWNER_INBOX), Status.SENT),
        ]

    def test_a_transient_failure_is_raised_over_a_refusal(self, contact):
        """The refusal is first, the outage second: the outage is raised,
        so a task retries."""
        errors = {
            STORE_INBOX: _refused(STORE_INBOX),
            OWNER_INBOX: ConnectionError("down"),
        }

        def fail(message, fail_silently=False):
            [address] = message.to
            raise errors[address]

        with (
            mock.patch.object(
                EmailMultiAlternatives, "send", autospec=True, side_effect=fail
            ),
            pytest.raises(ConnectionError),
        ):
            send_email(STAFF_TYPE, contact)

        assert _sent_to() == []
        assert _rows() == [
            (optout.address_hash(STORE_INBOX), Status.FAILED),
            (optout.address_hash(OWNER_INBOX), Status.FAILED),
        ]

    def test_a_retryable_failure_is_raised_over_one_no_retry_catches(
        self, contact
    ):
        """An address the backend cannot encode raises a ``ValueError``:
        not permanent, and no mail task retries it. The outage after it is
        what the task retries (``MAIL_TRANSIENT_ERRORS``)."""
        errors = {
            STORE_INBOX: ValueError("cannot encode the address"),
            OWNER_INBOX: ConnectionError("down"),
        }

        def fail(message, fail_silently=False):
            [address] = message.to
            raise errors[address]

        with (
            mock.patch.object(
                EmailMultiAlternatives, "send", autospec=True, side_effect=fail
            ),
            pytest.raises(ConnectionError),
        ):
            send_email(STAFF_TYPE, contact)

        assert _rows() == [
            (optout.address_hash(STORE_INBOX), Status.FAILED),
            (optout.address_hash(OWNER_INBOX), Status.FAILED),
        ]


class TestOneInbox:
    """The owner address is the contact address: one recipient."""

    @pytest.fixture(autouse=True)
    def _one(self, tenant):
        _owner_email(tenant, STORE_INBOX)

    @pytest.mark.parametrize(
        "error",
        [_refused(STORE_INBOX), ConnectionError("down")],
        ids=["refused", "transient"],
    )
    def test_its_failure_is_raised_as_it_was(self, contact, error):
        with (
            fails_for(STORE_INBOX, error, times=1),
            pytest.raises(type(error)) as raised,
        ):
            send_email(STAFF_TYPE, contact)

        # The transport raises a refusal again without its text
        # (``transport._without_addresses``): the same class, the same code.
        assert type(raised.value) is type(error)
        assert _sent_to() == []
        assert _rows() == [
            (optout.address_hash(STORE_INBOX), Status.FAILED),
        ]
