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
from django.utils import formats, timezone, translation
from django.utils.translation import gettext

from emails import events, inboxes, optout, suppression
from emails import tasks as email_tasks
from emails.emails import CHECK_KEY, SUPPRESSED_KEY
from emails.log import describe_failure
from emails.models import EmailInboxNotice, EmailLog, EmailSuppression
from emails.recipients import Recipient
from emails.registry import registry
from emails.send import Status, send_email
from emails.types import Audience, Owner, RenderEnv
from tenant.enum import TenantMembershipRole
from tests.integration.emails.conftest import STORE_INBOX
from tests.utils.celery import retry_signature
from tests.utils.dispatch import apply_in
from tests.utils.emails import fails_for, resend_answered
from tests.utils.staff import store_staff
from tests.utils.store_inboxes import (
    OWNER_ACCOUNT,
    PLATFORM_OPERATOR,
    SECOND_OWNER,
    SHOPPER,
    TEAM,
    alert_log,
    hold_now,
    notices,
    platform_notices,
    provider_event,
    send_staff_alert,
    suppressed_row,
    unknown_hold,
)

pytestmark = pytest.mark.django_db


class TestTheTypes:
    def test_the_store_staff_alerts_and_only_they_go_to_the_inboxes(self):
        to_inboxes = {t.key for t in registry.all_types() if t.to_store_inboxes}
        staff_alerts = {
            t.key
            for t in registry.types_for(Owner.STORE)
            if t.audience is Audience.STORE_STAFF
            # Mail to the one staff member it is about.
        } - {SUPPRESSED_KEY, CHECK_KEY, "team.catalogue_file_ready"}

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

        [notice] = notices()
        assert notice.to == [OWNER_ACCOUNT]
        assert "Contact Email" in notice.body
        assert set(_marks()) == {OWNER_ACCOUNT}
        # The platform's operators are told too (test_platform_notice.py).
        assert [m.to for m in platform_notices()] == [[PLATFORM_OPERATOR]]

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
        assert not EmailInboxNotice.objects.exists()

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


class TestLaterSkips:
    def test_a_skip_inside_the_interval_tells_nobody_again(self, owner):
        suppressed_row()
        _told(hours_ago=23)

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
        _told(hours_ago=23)

        with mock.patch.object(
            email_tasks.tell_owners_inbox_suppressed, "apply_async"
        ) as queued:
            inboxes.report(row)
            assert queued.call_count == 0

            EmailInboxNotice.objects.update(
                notified_at=timezone.now() - timedelta(hours=25)
            )
            inboxes.report(row)

        assert queued.call_count == 1
        assert queued.call_args.kwargs["args"] == [row.address_hash]

    def test_a_skip_after_the_interval_tells_the_owner_once_more(self, owner):
        suppressed_row()
        _told(hours_ago=25)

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

        assert _marks() == {}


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

    def _task(self, tenant, task_id: str, args=None):
        """One worker run of a dispatch (its own task id), as two skips
        queue two."""
        return apply_in(
            tenant,
            email_tasks.tell_owners_inbox_suppressed,
            args or [optout.address_hash(STORE_INBOX)],
            task_id=task_id,
        )

    def test_a_skip_queues_the_notice_for_an_owner_not_told_yet(self, second):
        """One owner told inside the interval is no reason to queue nothing:
        the other (an earlier task never reached them, or they were added
        since) is due, and the skip tells them alone."""
        row = suppressed_row()
        _told(hours_ago=1)

        with mock.patch.object(
            email_tasks.tell_owners_inbox_suppressed, "apply_async"
        ) as queued:
            inboxes.report(row)
            assert queued.call_count == 1

            _told(SECOND_OWNER, hours_ago=1)
            inboxes.report(row)

        assert queued.call_count == 1

    def test_the_skip_tells_the_owner_not_told_yet_alone(self, second):
        suppressed_row()
        _told(hours_ago=1)

        send_staff_alert()

        assert [m.to for m in notices()] == [[SECOND_OWNER]]
        assert set(_marks()) == {OWNER_ACCOUNT, SECOND_OWNER}

    def test_a_refused_owner_does_not_keep_it_from_the_next(self, second):
        suppressed_row()
        refused = smtplib.SMTPRecipientsRefused(
            {OWNER_ACCOUNT: (550, b"no such user")}
        )

        with fails_for(OWNER_ACCOUNT, refused, times=1):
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
        with fails_for(OWNER_ACCOUNT, refused, times=1):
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

    @pytest.mark.parametrize(
        "error",
        [
            smtplib.SMTPAuthenticationError(535, b"bad credentials"),
            resend_answered(401),
        ],
        ids=describe_failure,
    )
    def test_refused_credentials_are_no_refusal_by_the_owner(
        self, tenant, second, error
    ):
        """The next task (another skip's) tells them."""
        suppressed_row()
        with fails_for(OWNER_ACCOUNT, error, times=1):
            assert self._task(tenant, "first").get() == "failed, sent"
        assert set(_marks()) == {SECOND_OWNER}

        assert self._task(tenant, "second").get() == "sent, told_recently"

    def test_two_tasks_for_one_inbox_tell_each_owner_once(self, tenant, second):
        """Two skips queued two tasks. The first told the first owner and
        failed for the second for now; the second task must not tell the
        first owner again, whatever its own task id."""
        suppressed_row()
        with (
            fails_for(SECOND_OWNER, ConnectionError("down"), times=1),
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
            fails_for(OWNER_ACCOUNT, ConnectionError("down"), times=1),
            pytest.raises(Retry) as retried,
        ):
            self._task(tenant, "notice")
        assert [m.to for m in notices()] == [[SECOND_OWNER]]
        assert set(_marks()) == {SECOND_OWNER}

        retry = self._task(
            tenant, "notice", retry_signature(retried.value).args
        )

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


def _says_since(message, when, language: str) -> bool:
    """*message* gives *when* as the date the hold began, as its template
    renders it in *language*."""
    with translation.override(language):
        line = (
            f"{gettext('Suppressed since')}: "
            f"{formats.date_format(timezone.localtime(when), 'DATE_FORMAT')}"
        )
    return line in message.body


def test_a_hold_for_every_email_over_an_unknown_marketing_one_is_new(
    tenant, owner, settings
):
    """A hold written before holds had teams, for marketing, then a hard
    bounce: the inbox's alerts stop now, so the bounce writes a hold of its
    own, dated now, and the operators and the owner are told of that one.
    The marketing hold stays, and the team's removal lifts both."""
    marketing = unknown_hold(suppression.Scope.MARKETING)
    EmailSuppression.objects.filter(pk=marketing.pk).update(
        created_at=timezone.now() - timedelta(days=270)
    )
    marketing.refresh_from_db()

    suppression.suppress(
        alert_log(),
        reason=suppression.Reason.HARD_BOUNCE,
        scope=suppression.Scope.ALL,
        **hold_now(),
    )

    every_email = EmailSuppression.objects.get(scope=suppression.Scope.ALL)
    assert list(
        EmailSuppression.objects.order_by("pk").values_list(
            "pk", "team", "scope", "held_since", "created_at"
        )
    ) == [
        (
            marketing.pk,
            "",
            suppression.Scope.MARKETING,
            None,
            marketing.created_at,
        ),
        (
            every_email.pk,
            TEAM,
            suppression.Scope.ALL,
            every_email.held_since,
            every_email.created_at,
        ),
    ]
    [operators] = platform_notices()
    [owners] = notices()
    assert (operators.to, owners.to) == ([PLATFORM_OPERATOR], [OWNER_ACCOUNT])
    assert _says_since(
        operators, every_email.created_at, settings.LANGUAGE_CODE
    )
    assert _says_since(owners, every_email.created_at, "en")
    assert not _says_since(owners, marketing.created_at, "en")

    # This team's removal (``TEAM``: the platform's endpoint) at the
    # provider.
    with mock.patch.object(events, "endpoint_team", return_value=TEAM):
        events.removed(
            every_email.address_hash, timezone.now() + timedelta(seconds=1)
        )

    assert not EmailSuppression.objects.exists()


def test_a_hold_of_unknown_team_for_every_email_taken_tells_nobody(
    tenant, owner
):
    """One already for every email blocked the alerts before: an event
    that takes it is no news."""
    unknown_hold(suppression.Scope.ALL)

    suppression.suppress(
        alert_log(),
        reason=suppression.Reason.HARD_BOUNCE,
        scope=suppression.Scope.ALL,
        **hold_now(),
    )

    assert (platform_notices(), notices()) == ([], [])
