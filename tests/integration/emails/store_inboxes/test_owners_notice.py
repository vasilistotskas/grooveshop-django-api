"""A store's own inboxes on the suppression list (django#1130): which alerts
go to them, and the owners' email when one is suppressed (rate-limited,
sent to each owner on their own, never at a suppressed address)."""

from __future__ import annotations

import smtplib
from datetime import timedelta
from unittest import mock

import pytest
from celery.exceptions import Retry
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from emails import events, inboxes, optout, suppression
from emails import tasks as email_tasks
from emails.emails import CHECK_KEY, SUPPRESSED_KEY
from emails.models import EmailLog, EmailSuppression
from emails.recipients import Recipient
from emails.registry import registry
from emails.send import Status, send_email
from emails.types import Audience, Owner, RenderEnv
from tenant.enum import TenantMembershipRole
from tests.integration.emails.conftest import STORE_INBOX
from tests.utils.staff import store_staff
from tests.utils.store_inboxes import (
    NOTICE_SUBJECT,
    OWNER_ACCOUNT,
    SECOND_OWNER,
    SHOPPER,
    TEAM,
    alert_log,
    hold_now,
    notices,
    provider_event,
    send_staff_alert,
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
        } - {SUPPRESSED_KEY, CHECK_KEY}

        assert to_inboxes == staff_alerts
        assert {"team.new_order", "team.contact_message"} <= to_inboxes
        assert "ops.review_pending" in to_inboxes

    def test_the_notice_and_the_check_cannot_be_switched_off(self):
        assert registry.get(SUPPRESSED_KEY).required is True
        assert registry.get(CHECK_KEY).required is True


class TestTheOwnersAreTold:
    @pytest.mark.parametrize(
        ("kind", "detail"),
        [
            ("email.suppressed", {"suppressed": {"type": "OnAccountList"}}),
            ("email.bounced", {"bounce": {"type": "Permanent"}}),
        ],
    )
    def test_an_inbox_suppressed_by_an_event_emails_the_owner(
        self, tenant, owner, kind, detail
    ):
        log = alert_log()

        events.process(
            "m1",
            provider_event(log, kind, tenant.schema_name, **detail),
            team=TEAM,
        )

        [notice] = mail.outbox
        assert notice.subject == NOTICE_SUBJECT
        assert notice.to == [OWNER_ACCOUNT]
        assert "Contact Email" in notice.body
        row = EmailSuppression.objects.get()
        assert row.owner_notified_at is not None

    def test_a_marketing_only_row_on_an_inbox_tells_nobody(self, tenant, owner):
        log = alert_log()

        events.process(
            "m1",
            provider_event(log, "email.complained", tenant.schema_name),
            team=TEAM,
        )

        assert mail.outbox == []
        assert (
            EmailSuppression.objects.get().scope
            == EmailSuppression.Scope.MARKETING
        )

    def test_a_shoppers_address_tells_nobody(self, tenant, owner):
        log = alert_log(SHOPPER, key="order.shipped")

        events.process(
            "m1",
            provider_event(
                log,
                "email.suppressed",
                tenant.schema_name,
                suppressed={"type": "OnAccountList"},
            ),
            team=TEAM,
        )

        assert mail.outbox == []
        assert EmailSuppression.objects.get().owner_notified_at is None

    def test_it_never_goes_to_a_suppressed_address(self, tenant):
        """The owner's account address is the suppressed inbox itself: the
        other owner is told, that address is skipped and logged as any
        suppressed address is."""
        store_staff(tenant, role=TenantMembershipRole.OWNER, email=STORE_INBOX)
        store_staff(
            tenant, role=TenantMembershipRole.OWNER, email=OWNER_ACCOUNT
        )
        row = suppressed_row()

        inboxes.report(row)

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

        inboxes.report(row)

        assert mail.outbox == []
        assert list(
            EmailLog.objects.filter(type_key=SUPPRESSED_KEY).values_list(
                "status", flat=True
            )
        ) == [Status.SKIPPED_NO_RECIPIENT]


class TestLaterSkips:
    def test_a_skip_inside_the_interval_tells_nobody_again(self, owner):
        row = suppressed_row()
        EmailSuppression.objects.filter(pk=row.pk).update(
            owner_notified_at=timezone.now() - timedelta(hours=23)
        )

        deliveries = send_staff_alert()

        assert [(d.recipient.address, d.status) for d in deliveries] == [
            (STORE_INBOX, Status.SKIPPED_SUPPRESSED),
            ("owner-emails-store@example.com", Status.SENT),
        ]
        assert notices() == []

    def test_a_skip_inside_the_interval_queues_no_task(self, owner):
        """Every alert to the inbox is a skip: inside the interval none of
        them may queue a task, only for the task to find it told."""
        row = suppressed_row()
        EmailSuppression.objects.filter(pk=row.pk).update(
            owner_notified_at=timezone.now() - timedelta(hours=23)
        )
        row.refresh_from_db()

        with mock.patch.object(
            email_tasks.tell_owners_inbox_suppressed, "apply_async"
        ) as queued:
            inboxes.report(row)
            assert queued.call_count == 0

            EmailSuppression.objects.filter(pk=row.pk).update(
                owner_notified_at=timezone.now() - timedelta(hours=25)
            )
            row.refresh_from_db()
            inboxes.report(row)

        assert queued.call_count == 1
        assert queued.call_args.kwargs["args"] == [row.pk]

    def test_a_skip_after_the_interval_tells_the_owner_once_more(self, owner):
        row = suppressed_row()
        EmailSuppression.objects.filter(pk=row.pk).update(
            owner_notified_at=timezone.now() - timedelta(hours=25)
        )

        send_staff_alert()
        send_staff_alert()

        [notice] = notices()
        assert notice.to == [OWNER_ACCOUNT]
        assert "Alerts not sent since then: 1\n" in notice.body

    def test_a_shoppers_skip_tells_nobody(self, owner, open_email_gates):
        suppressed_row(SHOPPER)
        email_type = registry.get("order.shipped")
        recipient = Recipient(SHOPPER, "en")
        sample = email_type.sample(
            RenderEnv(language="en", recipient=recipient)
        )

        deliveries = send_email("order.shipped", sample, recipient=recipient)

        assert [d.status for d in deliveries] == [Status.SKIPPED_SUPPRESSED]
        assert mail.outbox == []

    def test_a_failed_notice_is_released_for_the_retry(self, owner):
        row = suppressed_row()

        with (
            mock.patch(
                "emails.transport.EmailMultiAlternatives.send",
                side_effect=ConnectionError("relay down"),
            ),
            pytest.raises(Retry),
        ):
            inboxes.report(row)

        row.refresh_from_db()
        assert row.owner_notified_at is None


class TestTheNoticeTask:
    """``tell_owners_inbox_suppressed`` re-reads the row and claims the
    notice before it sends, so copies of the task send it once."""

    def _run(self, row: EmailSuppression) -> str:
        return email_tasks.tell_owners_inbox_suppressed.run(row.pk)

    def test_two_runs_for_one_row_send_one_notice(self, owner):
        row = suppressed_row()

        assert self._run(row) == "sent"
        assert self._run(row) == "told_recently"

        assert [m.to for m in notices()] == [[OWNER_ACCOUNT]]

    def test_a_stamp_inside_the_interval_sends_nothing(self, owner):
        row = suppressed_row()
        told = timezone.now() - timedelta(hours=23)
        EmailSuppression.objects.filter(pk=row.pk).update(
            owner_notified_at=told
        )

        assert self._run(row) == "told_recently"

        assert notices() == []
        row.refresh_from_db()
        assert row.owner_notified_at == told

    def test_a_lifted_row_sends_nothing(self, owner):
        row = suppressed_row()
        EmailSuppression.objects.filter(pk=row.pk).delete()

        assert self._run(row) == "lifted"

        assert mail.outbox == []

    def test_a_row_that_is_not_an_inbox_sends_nothing(self, owner):
        row = suppressed_row(SHOPPER)

        assert self._run(row) == "not_an_inbox"

        assert mail.outbox == []
        row.refresh_from_db()
        assert row.owner_notified_at is None

    def test_a_failed_send_leaves_the_earlier_stamp(self, owner):
        """A notice due again (the last one is older than the interval)
        whose send fails leaves the last notice's time, so it stays due."""
        row = suppressed_row()
        told = timezone.now() - timedelta(hours=25)
        EmailSuppression.objects.filter(pk=row.pk).update(
            owner_notified_at=told
        )

        with (
            mock.patch(
                "emails.transport.EmailMultiAlternatives.send",
                side_effect=ConnectionError("relay down"),
            ),
            pytest.raises(ConnectionError),
        ):
            email_tasks.tell_owners_inbox_suppressed.run(row.pk)

        row.refresh_from_db()
        assert row.owner_notified_at == told


class TestEachOwnerIsToldOnItsOwn:
    """One owner's mailbox never keeps the notice from another, and a run
    that told nobody leaves the notice due."""

    @pytest.fixture
    def second(self, tenant, owner):
        return store_staff(
            tenant, role=TenantMembershipRole.OWNER, email=SECOND_OWNER
        )

    def _first_owner_fails(self, error: Exception):
        send = EmailMultiAlternatives.send

        def fail_for_the_first(message, fail_silently=False):
            if message.to == [OWNER_ACCOUNT]:
                raise error
            return send(message, fail_silently)

        return mock.patch.object(
            EmailMultiAlternatives,
            "send",
            autospec=True,
            side_effect=fail_for_the_first,
        )

    def _stamp(self, row: EmailSuppression):
        row.refresh_from_db()
        return row.owner_notified_at

    def test_a_refused_owner_does_not_keep_it_from_the_next(self, second):
        row = suppressed_row()
        refused = smtplib.SMTPRecipientsRefused(
            {OWNER_ACCOUNT: (550, b"no such user")}
        )

        with self._first_owner_fails(refused):
            outcome = email_tasks.tell_owners_inbox_suppressed.run(row.pk)

        assert outcome == "failed, sent"
        assert [m.to for m in notices()] == [[SECOND_OWNER]]
        assert self._stamp(row) is not None

    def test_a_transient_failure_tries_the_next_then_retries_unstamped(
        self, second
    ):
        row = suppressed_row()

        with (
            self._first_owner_fails(ConnectionError("relay down")),
            pytest.raises(ConnectionError),
        ):
            email_tasks.tell_owners_inbox_suppressed.run(row.pk)

        assert [m.to for m in notices()] == [[SECOND_OWNER]]
        assert self._stamp(row) is None

    def test_a_run_that_told_nobody_leaves_the_notice_due(self, owner):
        row = suppressed_row()
        suppressed_row(OWNER_ACCOUNT)

        outcome = email_tasks.tell_owners_inbox_suppressed.run(row.pk)

        assert outcome == "skipped_suppressed"
        assert notices() == []
        assert self._stamp(row) is None

    def test_a_store_without_an_owner_leaves_the_notice_due(self, tenant):
        row = suppressed_row()

        outcome = email_tasks.tell_owners_inbox_suppressed.run(row.pk)

        assert outcome == "skipped_no_recipient"
        assert self._stamp(row) is None


def test_suppress_widening_to_all_reports_and_a_repeat_does_not(tenant, owner):
    """A complaint (marketing) then a hard bounce on an inbox: the widening
    is when its alerts stop, so that is when the owner hears of it."""
    log = alert_log()
    reason, scope = suppression.Reason, suppression.Scope

    suppression.suppress(
        log, reason=reason.COMPLAINT, scope=scope.MARKETING, **hold_now()
    )
    assert mail.outbox == []

    suppression.suppress(
        log, reason=reason.HARD_BOUNCE, scope=scope.ALL, **hold_now()
    )
    assert [m.to for m in notices()] == [[OWNER_ACCOUNT]]

    suppression.suppress(
        log, reason=reason.PROVIDER, scope=scope.ALL, **hold_now()
    )
    assert len(notices()) == 1
