"""A store's own inboxes on the suppression list (django#1130): which alerts
go to them, and the owners' email when one is suppressed (rate-limited,
sent to each owner on their own, never at a suppressed address)."""

from __future__ import annotations

import smtplib
from datetime import datetime, timedelta
from unittest import mock

import pytest
from celery.exceptions import Retry
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from emails import optout
from emails import tasks as email_tasks
from emails.emails import SUPPRESSED_KEY
from emails.models import EmailInboxNotice, EmailLog, EmailSuppression
from emails.registry import registry
from emails.send import Status
from emails.types import Audience, Owner
from tenant.enum import TenantMembershipRole
from tests.integration.emails.conftest import STORE_INBOX
from tests.utils.dispatch import apply_in
from tests.utils.staff import store_staff
from tests.utils.store_inboxes import (
    OWNER_ACCOUNT,
    SECOND_OWNER,
    SHOPPER,
    notices,
    suppressed_row,
)

pytestmark = pytest.mark.django_db


class TestTheTypes:
    def test_the_store_staff_alerts_and_only_they_go_to_the_inboxes(self):
        to_inboxes = {t.key for t in registry.all_types() if t.to_store_inboxes}
        staff_alerts = {
            t.key
            for t in registry.types_for(Owner.STORE)
            if t.audience is Audience.STORE_STAFF
        } - {SUPPRESSED_KEY}

        assert to_inboxes == staff_alerts
        assert {"team.new_order", "team.contact_message"} <= to_inboxes
        assert "ops.review_pending" in to_inboxes

    def test_the_notice_cannot_be_switched_off(self):
        assert registry.get(SUPPRESSED_KEY).required is True


class TestTheOwnersAreTold:
    def test_it_never_goes_to_a_suppressed_address(self, tenant):
        """The owner's account address is the suppressed inbox itself: the
        other owner is told, that address is skipped and logged as any
        suppressed address is."""
        store_staff(tenant, role=TenantMembershipRole.OWNER, email=STORE_INBOX)
        store_staff(
            tenant, role=TenantMembershipRole.OWNER, email=OWNER_ACCOUNT
        )
        row = suppressed_row()

        email_tasks.tell_owners_inbox_suppressed.run(row.address_hash)

        assert [m.to for m in mail.outbox] == [[OWNER_ACCOUNT]]
        assert sorted(
            EmailLog.objects.filter(type_key=SUPPRESSED_KEY).values_list(
                "recipient_hash", "status"
            )
        ) == sorted(
            [
                (row.address_hash, Status.SKIPPED_SUPPRESSED),
                (optout.address_hash(OWNER_ACCOUNT), Status.SENT),
            ]
        )

    def test_a_store_without_an_owner_to_tell_logs_the_skip(self, tenant):
        row = suppressed_row()

        email_tasks.tell_owners_inbox_suppressed.run(row.address_hash)

        assert mail.outbox == []
        assert list(
            EmailLog.objects.filter(type_key=SUPPRESSED_KEY).values_list(
                "status", flat=True
            )
        ) == [Status.SKIPPED_NO_RECIPIENT]


def _told(owner: str = OWNER_ACCOUNT, *, hours_ago: float) -> datetime:
    """*owner* was told about the inbox *hours_ago*."""
    at = timezone.now() - timedelta(hours=hours_ago)
    EmailInboxNotice.objects.create(
        address_hash=optout.address_hash(STORE_INBOX),
        recipient_hash=optout.address_hash(owner),
        notified_at=at,
    )
    return at


def _marks() -> dict[str, datetime]:
    """When each owner (by address) was last told about the inbox."""
    owners = {
        optout.address_hash(address): address
        for address in (OWNER_ACCOUNT, SECOND_OWNER, STORE_INBOX)
    }
    return {
        owners[owner]: at
        for owner, at in EmailInboxNotice.objects.filter(
            address_hash=optout.address_hash(STORE_INBOX)
        ).values_list("recipient_hash", "notified_at")
    }


class TestTheNoticeTask:
    """``tell_owners_inbox_suppressed`` reads the inbox's holds again and
    each owner's last notice under its lock, so copies of the task tell
    each owner once."""

    def _run(self) -> str:
        return email_tasks.tell_owners_inbox_suppressed.run(
            optout.address_hash(STORE_INBOX)
        )

    def test_two_runs_for_one_inbox_send_one_notice(self, owner):
        suppressed_row()

        assert self._run() == "sent"
        assert self._run() == "told_recently"

        assert [m.to for m in notices()] == [[OWNER_ACCOUNT]]

    def test_a_mark_inside_the_interval_sends_nothing(self, owner):
        suppressed_row()
        told = _told(hours_ago=23)

        assert self._run() == "told_recently"

        assert notices() == []
        assert _marks() == {OWNER_ACCOUNT: told}

    def test_a_lifted_inbox_sends_nothing(self, owner):
        suppressed_row(scope=EmailSuppression.Scope.MARKETING)

        assert self._run() == "lifted"

        assert mail.outbox == []

    def test_an_address_that_is_not_an_inbox_sends_nothing(self, owner):
        row = suppressed_row(SHOPPER)

        assert (
            email_tasks.tell_owners_inbox_suppressed.run(row.address_hash)
            == "not_an_inbox"
        )

        assert mail.outbox == []
        assert not EmailInboxNotice.objects.exists()

    def test_a_failed_send_leaves_the_earlier_mark(self, owner):
        """A notice due again (the last one is older than the interval)
        whose send fails leaves the last notice's time, so it stays due."""
        suppressed_row()
        told = _told(hours_ago=25)

        with (
            mock.patch(
                "emails.transport.EmailMultiAlternatives.send",
                side_effect=ConnectionError("relay down"),
            ),
            pytest.raises(ConnectionError),
        ):
            self._run()

        assert _marks() == {OWNER_ACCOUNT: told}


class TestEachOwnerIsToldOnItsOwn:
    """One owner's mailbox never keeps the notice from another, each
    owner's final outcome is kept at once, and a transient failure is left
    for the retry, which tells that owner alone."""

    @pytest.fixture
    def second(self, tenant, owner):
        return store_staff(
            tenant, role=TenantMembershipRole.OWNER, email=SECOND_OWNER
        )

    def _owner_fails(self, address: str, error: Exception, *, times: int):
        """Sending to *address* raises *error* the first *times* times."""
        send = EmailMultiAlternatives.send
        left = [times]

        def fail(message, fail_silently=False):
            if message.to == [address] and left[0] > 0:
                left[0] -= 1
                raise error
            return send(message, fail_silently)

        return mock.patch.object(
            EmailMultiAlternatives, "send", autospec=True, side_effect=fail
        )

    def _task(self, tenant, task_id: str, args=None):
        """One worker run of a dispatch (its own task id), as two skips
        queue two."""
        return apply_in(
            tenant,
            email_tasks.tell_owners_inbox_suppressed,
            args or [optout.address_hash(STORE_INBOX)],
            task_id=task_id,
        )

    def test_a_refused_owner_does_not_keep_it_from_the_next(self, second):
        suppressed_row()
        refused = smtplib.SMTPRecipientsRefused(
            {OWNER_ACCOUNT: (550, b"no such user")}
        )

        with self._owner_fails(OWNER_ACCOUNT, refused, times=1):
            outcome = email_tasks.tell_owners_inbox_suppressed.run(
                optout.address_hash(STORE_INBOX)
            )

        assert outcome == "failed, sent"
        assert [m.to for m in notices()] == [[SECOND_OWNER]]
        assert set(_marks()) == {OWNER_ACCOUNT, SECOND_OWNER}

    def test_a_refusal_is_not_tried_again_inside_the_interval(
        self, tenant, second
    ):
        """Refused for good: a later task in the interval (another skip's)
        does not send to that owner again."""
        suppressed_row()
        refused = smtplib.SMTPRecipientsRefused(
            {OWNER_ACCOUNT: (550, b"no such user")}
        )
        with self._owner_fails(OWNER_ACCOUNT, refused, times=1):
            self._task(tenant, "first")

        later = self._task(tenant, "second")

        assert later.get() == "told_recently, told_recently"
        assert list(
            EmailLog.objects.filter(type_key=SUPPRESSED_KEY)
            .order_by("pk")
            .values_list("recipient_hash", "status")
        ) == [
            (optout.address_hash(OWNER_ACCOUNT), Status.FAILED),
            (optout.address_hash(SECOND_OWNER), Status.SENT),
        ]

    def test_two_tasks_for_one_inbox_tell_each_owner_once(self, tenant, second):
        """Two skips queued two tasks. The first told the first owner and
        failed for the second for now; the second task must not tell the
        first owner again, whatever its own task id."""
        suppressed_row()
        with (
            self._owner_fails(SECOND_OWNER, ConnectionError("down"), times=1),
            pytest.raises(Retry),
        ):
            self._task(tenant, "first")

        assert self._task(tenant, "second").get() == "told_recently, sent"

        assert [m.to for m in notices()] == [[OWNER_ACCOUNT], [SECOND_OWNER]]

    def test_the_retry_of_a_transient_failure_tells_that_owner_alone(
        self, tenant, second
    ):
        suppressed_row()
        with (
            self._owner_fails(OWNER_ACCOUNT, ConnectionError("down"), times=1),
            pytest.raises(Retry) as retried,
        ):
            self._task(tenant, "notice")
        assert [m.to for m in notices()] == [[SECOND_OWNER]]
        assert set(_marks()) == {SECOND_OWNER}

        retry = self._task(tenant, "notice", retried.value.sig.args)

        assert retry.get() == "sent, told_recently"
        assert [m.to for m in notices()] == [[SECOND_OWNER], [OWNER_ACCOUNT]]
        assert set(_marks()) == {OWNER_ACCOUNT, SECOND_OWNER}

    def test_an_owner_at_a_suppressed_address_is_marked(self, owner):
        """The skip is final inside the interval: no later task skips and
        logs it again."""
        suppressed_row()
        suppressed_row(OWNER_ACCOUNT)

        outcome = email_tasks.tell_owners_inbox_suppressed.run(
            optout.address_hash(STORE_INBOX)
        )

        assert outcome == "skipped_suppressed"
        assert notices() == []
        assert set(_marks()) == {OWNER_ACCOUNT}

    def test_a_store_without_an_owner_marks_nobody(self, tenant):
        suppressed_row()

        outcome = email_tasks.tell_owners_inbox_suppressed.run(
            optout.address_hash(STORE_INBOX)
        )

        assert outcome == "skipped_no_recipient"
        assert _marks() == {}
