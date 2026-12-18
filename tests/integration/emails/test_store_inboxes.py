"""A store's own inboxes on the suppression list (django#1130).

When an address the store's alerts go to is suppressed, the alerts to it are
still skipped, but the store is told: its owners by email (rate-limited,
never at a suppressed address), its admin on the dashboard and the store
profile. "Lift and test" takes the address off Resend's list (HTTP mocked at
``requests``), then off ours, then sends it a test; ``suppression.removed``
clears our row when the address leaves Resend's list another way. A
shopper's address keeps the strict behaviour it had.
"""

from __future__ import annotations

import json
import smtplib
from datetime import timedelta
from unittest import mock

import pytest
import requests
from celery.exceptions import Retry
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.urls import reverse
from django.utils import timezone, translation

from core.db.locks import LockWaitRanOut
from emails import events, inboxes, lift, optout, suppression
from emails import tasks as email_tasks
from emails.emails import CHECK_KEY, SUPPRESSED_KEY
from emails.models import EmailLog, EmailSuppression, EmailSuppressionRemoval
from emails.recipients import Recipient
from emails.registry import registry
from emails.resend import SUPPRESSIONS_URL
from emails.send import Status, send_email
from emails.types import Audience, Owner, RenderEnv
from tenant.enum import TenantMembershipRole
from tests.integration.emails.conftest import STORE_INBOX
from tests.integration.texts.conftest import staff_client
from tests.utils.concurrency import lock_held_elsewhere
from tests.utils.staff import store_staff

pytestmark = pytest.mark.django_db

OWNER_ACCOUNT = "boss@owner.test"
SECOND_OWNER = "partner@owner.test"
SHOPPER = "customer@example.test"
#: The team an event's endpoint speaks for (``events.endpoint_team``).
TEAM = EmailSuppression.Team.PLATFORM
STAFF_ALERT = "ops.builder_schedule_failed"
PLATFORM_KEY = "re_platform_key"
RESEND_ID = "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"
INBOX_MASKED = "o***@s***.test"
NOTICE_SUBJECT = (
    "[Acme Gadgets] Your store's alerts are not reaching o***@s***.test"
)
DIALOG = {"_form_submitted": "true"}


@pytest.fixture(autouse=True)
def _fresh(settings):
    cache.clear()
    settings.EMAIL_TRANSPORT = "smtp"
    settings.EMAIL_INBOX_NOTICE_INTERVAL_HOURS = 24
    settings.EMAIL_TEST_SENDS_PER_HOUR = 10
    mail.outbox.clear()
    with translation.override("en"):
        yield


@pytest.fixture
def owner(tenant):
    return store_staff(
        tenant, role=TenantMembershipRole.OWNER, email=OWNER_ACCOUNT
    )


def _response(status: int, body: dict | None = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body if body is not None else {}).encode()
    return response


def _hold() -> dict[str, object]:
    """A suppression event of :data:`TEAM`'s, happening now: each call is
    later than the one before."""
    return {"team": TEAM, "occurred_at": timezone.now()}


def _log(address: str = STORE_INBOX, key: str = STAFF_ALERT) -> EmailLog:
    return EmailLog.objects.create(
        type_key=key,
        status=Status.SENT,
        provider="resend",
        provider_message_id=RESEND_ID,
        recipient_hash=optout.address_hash(address),
        recipient_masked="o***@s***.test",
    )


def _event(log: EmailLog, kind: str, schema: str, **data) -> dict:
    return {
        "type": kind,
        "created_at": "2026-11-02T10:00:00.000Z",
        "data": {
            "email_id": log.provider_message_id,
            "tags": {"schema": schema, "log": str(log.uuid)},
            **data,
        },
    }


def _suppressed(
    address: str = STORE_INBOX,
    *,
    scope=EmailSuppression.Scope.ALL,
    team: str = TEAM,
) -> EmailSuppression:
    """A row as an event of *team*'s writes it, held from now."""
    return EmailSuppression.objects.create(
        address_hash=optout.address_hash(address),
        recipient_masked=INBOX_MASKED,
        reason=EmailSuppression.Reason.PROVIDER,
        scope=scope,
        team=team,
        held_since=timezone.now(),
    )


def _notices() -> list[mail.EmailMessage]:
    return [m for m in mail.outbox if m.subject == NOTICE_SUBJECT]


def _send_staff_alert():
    email_type = registry.get(STAFF_ALERT)
    sample = email_type.sample(
        RenderEnv(language="en", recipient=Recipient(STORE_INBOX, "en"))
    )
    return send_email(STAFF_ALERT, sample)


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
        log = _log()

        events.process(
            "m1", _event(log, kind, tenant.schema_name, **detail), team=TEAM
        )

        [notice] = mail.outbox
        assert notice.subject == NOTICE_SUBJECT
        assert notice.to == [OWNER_ACCOUNT]
        assert "Contact Email" in notice.body
        row = EmailSuppression.objects.get()
        assert row.owner_notified_at is not None

    def test_a_marketing_only_row_on_an_inbox_tells_nobody(self, tenant, owner):
        log = _log()

        events.process(
            "m1", _event(log, "email.complained", tenant.schema_name), team=TEAM
        )

        assert mail.outbox == []
        assert (
            EmailSuppression.objects.get().scope
            == EmailSuppression.Scope.MARKETING
        )

    def test_a_shoppers_address_tells_nobody(self, tenant, owner):
        log = _log(SHOPPER, key="order.shipped")

        events.process(
            "m1",
            _event(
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
        row = _suppressed()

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
        row = _suppressed()

        inboxes.report(row)

        assert mail.outbox == []
        assert list(
            EmailLog.objects.filter(type_key=SUPPRESSED_KEY).values_list(
                "status", flat=True
            )
        ) == [Status.SKIPPED_NO_RECIPIENT]


class TestLaterSkips:
    def test_a_skip_inside_the_interval_tells_nobody_again(self, owner):
        row = _suppressed()
        EmailSuppression.objects.filter(pk=row.pk).update(
            owner_notified_at=timezone.now() - timedelta(hours=23)
        )

        deliveries = _send_staff_alert()

        assert [(d.recipient.address, d.status) for d in deliveries] == [
            (STORE_INBOX, Status.SKIPPED_SUPPRESSED),
            ("owner-emails-store@example.com", Status.SENT),
        ]
        assert _notices() == []

    def test_a_skip_inside_the_interval_queues_no_task(self, owner):
        """Every alert to the inbox is a skip: inside the interval none of
        them may queue a task, only for the task to find it told."""
        row = _suppressed()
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
        row = _suppressed()
        EmailSuppression.objects.filter(pk=row.pk).update(
            owner_notified_at=timezone.now() - timedelta(hours=25)
        )

        _send_staff_alert()
        _send_staff_alert()

        [notice] = _notices()
        assert notice.to == [OWNER_ACCOUNT]
        assert "Alerts not sent since then: 1\n" in notice.body

    def test_a_shoppers_skip_tells_nobody(self, owner, open_email_gates):
        _suppressed(SHOPPER)
        email_type = registry.get("order.shipped")
        recipient = Recipient(SHOPPER, "en")
        sample = email_type.sample(
            RenderEnv(language="en", recipient=recipient)
        )

        deliveries = send_email("order.shipped", sample, recipient=recipient)

        assert [d.status for d in deliveries] == [Status.SKIPPED_SUPPRESSED]
        assert mail.outbox == []

    def test_a_failed_notice_is_released_for_the_retry(self, owner):
        row = _suppressed()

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
        row = _suppressed()

        assert self._run(row) == "sent"
        assert self._run(row) == "told_recently"

        assert [m.to for m in _notices()] == [[OWNER_ACCOUNT]]

    def test_a_stamp_inside_the_interval_sends_nothing(self, owner):
        row = _suppressed()
        told = timezone.now() - timedelta(hours=23)
        EmailSuppression.objects.filter(pk=row.pk).update(
            owner_notified_at=told
        )

        assert self._run(row) == "told_recently"

        assert _notices() == []
        row.refresh_from_db()
        assert row.owner_notified_at == told

    def test_a_lifted_row_sends_nothing(self, owner):
        row = _suppressed()
        EmailSuppression.objects.filter(pk=row.pk).delete()

        assert self._run(row) == "lifted"

        assert mail.outbox == []

    def test_a_row_that_is_not_an_inbox_sends_nothing(self, owner):
        row = _suppressed(SHOPPER)

        assert self._run(row) == "not_an_inbox"

        assert mail.outbox == []
        row.refresh_from_db()
        assert row.owner_notified_at is None

    def test_a_failed_send_leaves_the_earlier_stamp(self, owner):
        """A notice due again (the last one is older than the interval)
        whose send fails leaves the last notice's time, so it stays due."""
        row = _suppressed()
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
        row = _suppressed()
        refused = smtplib.SMTPRecipientsRefused(
            {OWNER_ACCOUNT: (550, b"no such user")}
        )

        with self._first_owner_fails(refused):
            outcome = email_tasks.tell_owners_inbox_suppressed.run(row.pk)

        assert outcome == "failed, sent"
        assert [m.to for m in _notices()] == [[SECOND_OWNER]]
        assert self._stamp(row) is not None

    def test_a_transient_failure_tries_the_next_then_retries_unstamped(
        self, second
    ):
        row = _suppressed()

        with (
            self._first_owner_fails(ConnectionError("relay down")),
            pytest.raises(ConnectionError),
        ):
            email_tasks.tell_owners_inbox_suppressed.run(row.pk)

        assert [m.to for m in _notices()] == [[SECOND_OWNER]]
        assert self._stamp(row) is None

    def test_a_run_that_told_nobody_leaves_the_notice_due(self, owner):
        row = _suppressed()
        _suppressed(OWNER_ACCOUNT)

        outcome = email_tasks.tell_owners_inbox_suppressed.run(row.pk)

        assert outcome == "skipped_suppressed"
        assert _notices() == []
        assert self._stamp(row) is None

    def test_a_store_without_an_owner_leaves_the_notice_due(self, tenant):
        row = _suppressed()

        outcome = email_tasks.tell_owners_inbox_suppressed.run(row.pk)

        assert outcome == "skipped_no_recipient"
        assert self._stamp(row) is None


class TestTheAdminShowsIt:
    def test_the_dashboard_names_the_setting_and_the_skips(self, tenant, owner):
        client, _ = staff_client(tenant)
        row = _suppressed()
        # An alert to the inbox counts; the owner's own order email to the
        # same address does not.
        for key in (STAFF_ALERT, "order.shipped"):
            EmailLog.objects.create(
                type_key=key,
                status=Status.SKIPPED_SUPPRESSED,
                recipient_hash=row.address_hash,
                recipient_masked=INBOX_MASKED,
            )

        html = client.get(reverse("admin:index")).content.decode()

        assert (
            "Your store&#x27;s alerts are not reaching o***@s***.test" in html
        )
        assert "(Contact Email)" in html
        assert "skipped: 1 since" in html
        assert (
            reverse("admin:emails_emailsuppression_change", args=[row.pk])
            in html
        )

    def test_the_store_profile_warns_above_the_setting(self, tenant, owner):
        client, _ = staff_client(tenant)
        _suppressed()

        html = client.get(
            reverse("admin:tenant_tenant_change", args=[tenant.pk])
        ).content.decode()

        assert (
            "Your store&#x27;s alerts are not reaching o***@s***.test" in html
        )

    def test_no_warning_without_a_suppressed_inbox(self, tenant, owner):
        client, _ = staff_client(tenant)
        _suppressed(SHOPPER)
        _suppressed(
            "owner-emails-store@example.com",
            scope=EmailSuppression.Scope.MARKETING,
        )

        dashboard = client.get(reverse("admin:index")).content.decode()
        profile = client.get(
            reverse("admin:tenant_tenant_change", args=[tenant.pk])
        ).content.decode()

        assert "alerts are not reaching" not in dashboard
        assert "alerts are not reaching" not in profile


@pytest.fixture
def held_elsewhere():
    """Whether another schema on the platform's team suppresses the address.
    This suite has one physical schema, where every "other" schema reads
    the row being lifted, so the answer is set here; ``tests_mt`` proves
    the rule on real schemas."""
    with mock.patch(
        "emails.lift.held_elsewhere", return_value=False
    ) as patched:
        yield patched


@pytest.fixture
def resend(settings, held_elsewhere):
    settings.EMAIL_TRANSPORT = "resend"
    settings.RESEND_API_KEY = PLATFORM_KEY
    with (
        mock.patch(
            "emails.resend.requests.delete",
            return_value=_response(
                200,
                {"object": "suppression", "id": "s_1", "deleted": True},
            ),
        ) as delete,
        mock.patch(
            "emails.resend.requests.post",
            return_value=_response(200, {"id": RESEND_ID}),
        ) as post,
    ):
        yield delete, post


def _lift(client, row):
    return client.post(
        reverse("admin:emails_emailsuppression_lift_and_test", args=[row.pk]),
        DIALOG,
    )


class TestLiftAndTest:
    def test_it_lifts_at_resend_then_here_then_tests(
        self, tenant, owner, resend, settings
    ):
        delete, post = resend
        client, user = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        response = _lift(client, row)

        assert response.status_code == 200
        assert response.headers["HX-Redirect"] == reverse(
            "admin:emails_emailsuppression_changelist"
        )
        delete.assert_called_once_with(
            f"{SUPPRESSIONS_URL}/owner@store.test",
            headers={"Authorization": f"Bearer {PLATFORM_KEY}"},
            timeout=settings.EMAIL_SEND_TIMEOUT,
        )
        assert not EmailSuppression.objects.exists()
        entry = LogEntry.objects.get(action_flag=DELETION)
        assert entry.user_id == user.pk
        assert entry.object_id == str(row.pk)
        post.assert_called_once()
        body = post.call_args.kwargs["json"]
        assert body["to"] == [STORE_INBOX]
        assert body["subject"] == (
            "[Test] [Acme Gadgets] Your store's alerts reach o***@s***.test"
        )
        test = EmailLog.objects.get(type_key=CHECK_KEY)
        assert test.status == Status.SENT
        assert test.is_test is True
        assert test.triggered_by_staff_id == user.pk
        assert test.recipient_hash == row.address_hash

    @pytest.mark.parametrize(
        "answer",
        [
            _response(500, {"name": "application_error"}),
            _response(422, {"name": "validation_error"}),
            _response(200, {"object": "suppression", "id": "s_1"}),
            _response(200, {"deleted": False}),
        ],
        ids=["500", "422", "no-confirmation", "deleted-false"],
    )
    def test_anything_but_resends_confirmation_keeps_the_row(
        self, tenant, owner, resend, answer
    ):
        delete, post = resend
        delete.return_value = answer
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        response = _lift(client, row)

        assert response.headers["HX-Redirect"] == reverse(
            "admin:emails_emailsuppression_change", args=[row.pk]
        )
        assert EmailSuppression.objects.filter(pk=row.pk).exists()
        assert not LogEntry.objects.filter(action_flag=DELETION).exists()
        post.assert_not_called()
        assert not EmailLog.objects.filter(type_key=CHECK_KEY).exists()

    def test_an_address_resend_does_not_hold_is_lifted_here_and_tested(
        self, tenant, owner, resend
    ):
        """A 404 ``not_found``: Resend's list has no suppression of the
        address (already removed there), so only ours is left to lift."""
        delete, post = resend
        delete.return_value = _response(
            404, {"name": "not_found", "message": "Suppression not found"}
        )
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        response = _lift(client, row)

        assert response.headers["HX-Redirect"] == reverse(
            "admin:emails_emailsuppression_changelist"
        )
        assert not EmailSuppression.objects.exists()
        post.assert_called_once()
        assert post.call_args.kwargs["json"]["to"] == [STORE_INBOX]
        assert EmailLog.objects.get(type_key=CHECK_KEY).status == Status.SENT

    @pytest.mark.parametrize(
        "error", [requests.ConnectionError, requests.ConnectTimeout]
    )
    def test_an_unreachable_resend_keeps_the_row_and_logs_no_address(
        self, tenant, owner, resend, caplog, error
    ):
        """``requests`` quotes the URL, which holds the address, in its
        connection errors: none of it may reach the log."""
        delete, post = resend
        delete.side_effect = error(
            "HTTPSConnectionPool(host='api.resend.com', port=443): Max "
            f"retries exceeded with url: /suppressions/{STORE_INBOX}"
        )
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        with caplog.at_level("DEBUG"):
            _lift(client, row)

        assert EmailSuppression.objects.filter(pk=row.pk).exists()
        post.assert_not_called()
        expected = (
            "The provider did not lift a suppressed store inbox: Resend "
            f"could not be reached ({error.__name__})"
        )
        assert [
            r.getMessage() for r in caplog.records if r.name == "emails.admin"
        ] == [expected]
        assert STORE_INBOX not in caplog.text

    def test_a_failed_test_send_logs_no_address(
        self, tenant, owner, resend, settings, caplog
    ):
        """An SMTP refusal names the recipient: only its class is logged."""
        settings.EMAIL_TRANSPORT = "smtp"
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        with (
            mock.patch(
                "emails.transport.EmailMultiAlternatives.send",
                side_effect=smtplib.SMTPRecipientsRefused(
                    {STORE_INBOX: (550, b"no such user")}
                ),
            ),
            caplog.at_level("DEBUG"),
        ):
            response = _lift(client, row)

        assert response.headers["HX-Redirect"] == reverse(
            "admin:emails_emailsuppression_changelist"
        )
        assert not EmailSuppression.objects.filter(pk=row.pk).exists()
        admin_records = [r for r in caplog.records if r.name == "emails.admin"]
        assert [r.getMessage() for r in admin_records] == [
            "Test of a lifted store inbox failed: SMTPRecipientsRefused"
        ]
        assert [r.exc_info for r in admin_records] == [None]

    def test_a_test_refused_for_good_puts_the_row_back(
        self, tenant, owner, resend, settings
    ):
        """An SMTP 5xx at send time: no provider event will suppress the
        address again, so the row comes back, a hold of ours alone, and
        the owner, told before, is not told again."""
        settings.EMAIL_TRANSPORT = "smtp"
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()
        told = timezone.now() - timedelta(hours=1)
        EmailSuppression.objects.filter(pk=row.pk).update(
            owner_notified_at=told
        )
        row.refresh_from_db()

        with mock.patch(
            "emails.transport.EmailMultiAlternatives.send",
            side_effect=smtplib.SMTPRecipientsRefused(
                {STORE_INBOX: (550, b"no such user")}
            ),
        ):
            response = _lift(client, row)

        assert response.headers["HX-Redirect"] == reverse(
            "admin:emails_emailsuppression_changelist"
        )
        back = EmailSuppression.objects.get()
        assert (
            back.address_hash,
            back.recipient_masked,
            back.reason,
            back.scope,
            back.team,
            back.held_since,
            back.owner_notified_at,
        ) == (
            row.address_hash,
            row.recipient_masked,
            row.reason,
            row.scope,
            "",
            None,
            told,
        )
        refused = (
            f"{INBOX_MASKED} refused the test email, so it is suppressed "
            "again. The email log has the reason."
        )
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            refused
        ]
        assert _notices() == []

    def test_a_test_resend_rejects_puts_the_row_back(
        self, tenant, owner, resend
    ):
        """A Resend 422 at send time: the message never reaches the list,
        so no ``email.suppressed`` follows."""
        _delete, post = resend
        post.return_value = _response(422, {"name": "validation_error"})
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        _lift(client, row)

        back = EmailSuppression.objects.get()
        assert (back.address_hash, back.team) == (row.address_hash, "")

    def test_a_test_that_fails_for_now_leaves_it_lifted(
        self, tenant, owner, resend, settings
    ):
        settings.EMAIL_TRANSPORT = "smtp"
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        with mock.patch(
            "emails.transport.EmailMultiAlternatives.send",
            side_effect=smtplib.SMTPRecipientsRefused(
                {STORE_INBOX: (451, b"try again later")}
            ),
        ):
            response = _lift(client, row)

        assert not EmailSuppression.objects.exists()
        failed = (
            f"{INBOX_MASKED} was lifted, but the test email could not be "
            "sent. The email log has the reason."
        )
        assert [str(m) for m in get_messages(response.wsgi_request)] == [failed]

    def test_a_lift_keeps_the_time_it_was_removed_at_resend(
        self, tenant, owner, resend
    ):
        """A bounce from before the lift, delivered after it, is about the
        hold the lift removed."""
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()
        before = timezone.now()

        _lift(client, row)

        removal = EmailSuppressionRemoval.objects.get()
        assert (removal.address_hash, removal.team) == (row.address_hash, TEAM)
        assert row.held_since < before <= removal.removed_at <= timezone.now()
        suppression.suppress(
            EmailLog.objects.get(type_key=CHECK_KEY),
            reason=suppression.Reason.HARD_BOUNCE,
            scope=suppression.Scope.ALL,
            team=TEAM,
            occurred_at=before,
        )
        assert not EmailSuppression.objects.exists()

    def test_a_hold_that_changed_since_it_was_shown_is_not_lifted(
        self, tenant, owner, resend
    ):
        """The address bounced again after the staff member opened the
        row: nothing is lifted and the provider is not asked."""
        delete, post = resend
        _client, user = staff_client(tenant, TenantMembershipRole.OWNER)
        shown = _suppressed()
        EmailSuppression.objects.filter(pk=shown.pk).update(
            held_since=shown.held_since + timedelta(seconds=1)
        )

        with pytest.raises(lift.HoldChanged):
            lift.lift(user, shown, record=lambda rows: None)

        delete.assert_not_called()
        post.assert_not_called()
        assert EmailSuppression.objects.filter(pk=shown.pk).exists()
        assert not EmailSuppressionRemoval.objects.exists()

    @pytest.mark.parametrize(
        "error",
        [lift.HoldChanged, LockWaitRanOut("emails:suppression:x")],
        ids=["changed", "lock-wait"],
    )
    def test_the_admin_says_a_changed_address_was_not_lifted(
        self, tenant, owner, resend, error
    ):
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        with mock.patch("emails.lift.lift", side_effect=error):
            response = _lift(client, row)

        assert response.headers["HX-Redirect"] == reverse(
            "admin:emails_emailsuppression_change", args=[row.pk]
        )
        changed = (
            "This address changed while you were lifting it, so nothing "
            "was lifted. Reload the page and try again."
        )
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            changed
        ]

    def test_an_address_another_schema_suppresses_is_refused(
        self, tenant, owner, resend, held_elsewhere, settings
    ):
        delete, post = resend
        settings.EMAIL_TEST_SENDS_PER_HOUR = 1
        held_elsewhere.return_value = True
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        response = _lift(client, row)

        assert response.headers["HX-Redirect"] == reverse(
            "admin:emails_emailsuppression_change", args=[row.pk]
        )
        held_elsewhere.assert_called_once_with(row.address_hash)
        delete.assert_not_called()
        post.assert_not_called()
        assert EmailSuppression.objects.filter(pk=row.pk).exists()
        refusal = (
            "This address is also suppressed for another store or for the "
            "platform, which share the email provider's suppression list "
            "with your store, so only the platform's staff can lift it. "
            "Contact support."
        )
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            refusal
        ]

        # The refusal spent none of the hour's one test: once nothing else
        # holds the address, the same staff member can lift it.
        held_elsewhere.return_value = False
        _lift(client, row)
        delete.assert_called_once()
        assert not EmailSuppression.objects.exists()

    def test_a_store_on_its_own_team_does_not_ask_the_other_schemas(
        self, tenant, owner, resend, held_elsewhere
    ):
        delete, _post = resend
        held_elsewhere.return_value = True
        tenant.from_email = "orders@brand.test"
        tenant.from_email_verified = True
        tenant.resend_api_key = "re_store_key"
        tenant.save()
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)

        _lift(client, _suppressed())

        held_elsewhere.assert_not_called()
        delete.assert_called_once()
        assert not EmailSuppression.objects.exists()

    def test_a_store_on_its_own_team_lifts_with_its_own_key(
        self, tenant, owner, resend
    ):
        delete, _post = resend
        tenant.from_email = "orders@brand.test"
        tenant.from_email_verified = True
        tenant.resend_api_key = "re_store_key"
        tenant.save()
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)

        _lift(client, _suppressed())

        assert delete.call_args.kwargs["headers"] == {
            "Authorization": "Bearer re_store_key"
        }

    def test_over_smtp_there_is_no_provider_list_to_lift(
        self, tenant, owner, resend, settings
    ):
        delete, _post = resend
        settings.EMAIL_TRANSPORT = "smtp"
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)

        _lift(client, _suppressed())

        delete.assert_not_called()
        assert not EmailSuppression.objects.exists()
        [test] = mail.outbox
        assert test.to == [STORE_INBOX]

    def test_a_shoppers_row_cannot_be_lifted(self, tenant, owner, resend):
        delete, _post = resend
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed(SHOPPER)

        response = _lift(client, row)

        assert response.status_code == 403
        delete.assert_not_called()
        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    def test_staff_may_not_lift(self, tenant, owner, resend):
        delete, _post = resend
        client, _ = staff_client(tenant, TenantMembershipRole.STAFF)
        row = _suppressed()

        response = _lift(client, row)

        assert response.status_code == 403
        delete.assert_not_called()
        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    def test_it_spends_the_test_allowance_before_resend(
        self, tenant, owner, resend, settings
    ):
        delete, _post = resend
        settings.EMAIL_TEST_SENDS_PER_HOUR = 0
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = _suppressed()

        _lift(client, row)

        delete.assert_not_called()
        assert EmailSuppression.objects.filter(pk=row.pk).exists()


class TestSuppressionRemoved:
    def _removed(self, address: str, at: str) -> dict:
        return {
            "type": "suppression.removed",
            "created_at": at,
            "data": {
                "id": "e169aa45-1ecf-4183-9955-b1499d5701d3",
                "email": address,
                "origin": "bounce",
                "source_id": None,
                "created_at": "2026-11-15T08:12:45.120Z",
            },
        }

    def _apply(self, payload: dict) -> bool:
        """What the receiver and the task do: ``False`` when dropped."""
        removal = events.removal_of(payload)
        if removal is None:
            return False
        email_tasks.apply_suppression_removal.run(*removal)
        return True

    def test_a_removal_at_resend_clears_our_row(self):
        row = _suppressed()
        later = (row.held_since + timedelta(seconds=1)).isoformat()

        assert self._apply(self._removed(STORE_INBOX, later)) is True

        assert not EmailSuppression.objects.exists()

    def test_a_row_written_after_the_removal_is_kept(self):
        """The address bounced again after Resend let it go (the lift's own
        test): a late delivery of the removal must not undo it."""
        row = _suppressed()
        earlier = (row.held_since - timedelta(seconds=1)).isoformat()

        assert self._apply(self._removed(STORE_INBOX, earlier)) is True

        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    def test_another_address_is_untouched(self):
        row = _suppressed()
        later = (row.held_since + timedelta(seconds=1)).isoformat()

        self._apply(self._removed(SHOPPER, later))

        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    @pytest.mark.parametrize(
        "team",
        [EmailSuppression.Team.OWN, ""],
        ids=["another-team", "ours-alone"],
    )
    def test_only_the_endpoints_teams_holds_are_lifted(self, team):
        """This suite runs in ``public``: the removal came through the
        platform's endpoint, so a store's own team's hold, or one no
        provider holds, is not its to lift."""
        row = _suppressed(team=team)
        later = (row.held_since + timedelta(seconds=1)).isoformat()

        assert self._apply(self._removed(STORE_INBOX, later)) is True

        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    def test_an_event_older_than_the_removal_does_not_suppress_again(self):
        """A bounce delivered late, after Resend let the address go: its
        hold is gone, so it must not write one here."""
        removed_at = timezone.now()
        self._apply(self._removed(STORE_INBOX, removed_at.isoformat()))
        log = _log()
        bounce = {
            "reason": suppression.Reason.HARD_BOUNCE,
            "scope": suppression.Scope.ALL,
            "team": TEAM,
        }

        suppression.suppress(
            log, occurred_at=removed_at - timedelta(seconds=1), **bounce
        )
        assert not EmailSuppression.objects.exists()

        after = removed_at + timedelta(seconds=1)
        suppression.suppress(log, occurred_at=after, **bounce)
        row = EmailSuppression.objects.get()
        assert (row.team, row.held_since) == (TEAM, after)

    def test_a_newer_event_keeps_the_hold_from_a_delayed_removal(self):
        """Bounced, removed at Resend, bounced again; the removal arrives
        after the second bounce. The second hold is Resend's now."""
        row = _suppressed()
        bounced_again = row.held_since + timedelta(seconds=2)
        suppression.suppress(
            _log(),
            reason=suppression.Reason.HARD_BOUNCE,
            scope=suppression.Scope.ALL,
            team=TEAM,
            occurred_at=bounced_again,
        )
        in_between = (row.held_since + timedelta(seconds=1)).isoformat()

        self._apply(self._removed(STORE_INBOX, in_between))

        row.refresh_from_db()
        assert (row.team, row.held_since) == (TEAM, bounced_again)

    def test_an_older_event_leaves_the_hold_as_it_is(self):
        row = _suppressed()
        held = (row.team, row.held_since)

        suppression.suppress(
            _log(),
            reason=suppression.Reason.PROVIDER,
            scope=suppression.Scope.ALL,
            team=EmailSuppression.Team.OWN,
            occurred_at=row.held_since - timedelta(seconds=1),
        )

        row.refresh_from_db()
        assert (row.team, row.held_since) == held

    @pytest.mark.parametrize(
        "payload",
        [
            {"type": "suppression.removed", "created_at": "2026-11-17T19:32Z"},
            {
                "type": "suppression.removed",
                "data": {"email": STORE_INBOX},
            },
        ],
        ids=["no-address", "no-time"],
    )
    def test_an_event_without_an_address_or_a_time_is_dropped(self, payload):
        row = _suppressed()

        assert self._apply(payload) is False

        assert EmailSuppression.objects.filter(pk=row.pk).exists()


class TestOneWriterOfAnAddressAtATime:
    """Each writer of an address's suppressions takes its lock: while
    another session holds it, each waits (here until its 200 ms run out)
    and writes nothing."""

    def _lock(self) -> str:
        return f"emails:suppression:{optout.address_hash(STORE_INBOX)}"

    @pytest.mark.django_db(transaction=True)
    def test_an_event_waits(self):
        log = _log()

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            suppression.suppress(
                log,
                reason=suppression.Reason.HARD_BOUNCE,
                scope=suppression.Scope.ALL,
                **_hold(),
            )

        assert not EmailSuppression.objects.exists()

    @pytest.mark.django_db(transaction=True)
    def test_a_removal_waits(self):
        row = _suppressed()

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            events.removed(
                row.address_hash, row.held_since + timedelta(seconds=1)
            )

        assert EmailSuppression.objects.filter(pk=row.pk).exists()
        assert not EmailSuppressionRemoval.objects.exists()

    @pytest.mark.django_db(transaction=True)
    def test_the_lift_waits(self, tenant, resend):
        delete, _post = resend
        row = _suppressed()

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            lift.lift(object(), row, record=lambda rows: None)

        delete.assert_not_called()
        assert EmailSuppression.objects.filter(pk=row.pk).exists()


def test_suppress_widening_to_all_reports_and_a_repeat_does_not(tenant, owner):
    """A complaint (marketing) then a hard bounce on an inbox: the widening
    is when its alerts stop, so that is when the owner hears of it."""
    log = _log()
    reason, scope = suppression.Reason, suppression.Scope

    suppression.suppress(
        log, reason=reason.COMPLAINT, scope=scope.MARKETING, **_hold()
    )
    assert mail.outbox == []

    suppression.suppress(
        log, reason=reason.HARD_BOUNCE, scope=scope.ALL, **_hold()
    )
    assert [m.to for m in _notices()] == [[OWNER_ACCOUNT]]

    suppression.suppress(
        log, reason=reason.PROVIDER, scope=scope.ALL, **_hold()
    )
    assert len(_notices()) == 1
