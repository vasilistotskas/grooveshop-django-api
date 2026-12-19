"""The admin's side of a suppressed store inbox (django#1130): the dashboard
and store-profile alerts, and "Lift and test", which takes the address off
Resend's list (HTTP mocked at ``requests``), then off ours, then sends it a
test."""

from __future__ import annotations

import smtplib
from contextlib import nullcontext
from datetime import timedelta
from unittest import mock

import pytest
import requests
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.messages import get_messages
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from django_tenants.utils import get_public_schema_name

from core.db.locks import LockWaitRanOut
from emails import inboxes, lift, optout, suppression
from emails.emails import CHECK_KEY
from emails.models import (
    EmailInboxNotice,
    EmailLog,
    EmailSuppression,
    EmailSuppressionRemoval,
)
from emails.resend import SUPPRESSIONS_URL
from emails.send import Status
from tenant.enum import TenantMembershipRole
from tenant.membership import bound_tenant
from tenant.models import Tenant
from tests.integration.emails.conftest import STORE_INBOX
from tests.integration.texts.conftest import staff_client
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_inboxes import (
    DIALOG,
    INBOX_MASKED,
    OWNER_ACCOUNT,
    PLATFORM_KEY,
    SHOPPER,
    STAFF_ALERT,
    TEAM,
    alert_log,
    lift_dialog,
    lift_via_admin,
    notices,
    resend_answer,
    send_staff_alert,
    suppressed_row,
)

pytestmark = pytest.mark.django_db

CHANGED = (
    "This address changed while you were lifting it, so nothing was lifted. "
    "Reload the page and try again."
)


class TestTheAdminShowsIt:
    def test_the_dashboard_names_the_setting_and_the_skips(self, tenant, owner):
        client, _ = staff_client(tenant)
        row = suppressed_row()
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

    def test_an_inbox_two_teams_hold_is_one_warning(self, tenant, owner):
        client, _ = staff_client(tenant)
        oldest = suppressed_row(team=EmailSuppression.Team.OWN)
        suppressed_row()

        html = client.get(reverse("admin:index")).content.decode()

        assert html.count("alerts are not reaching o***@s***.test") == 1
        assert (
            reverse("admin:emails_emailsuppression_change", args=[oldest.pk])
            in html
        )

    def test_the_store_profile_warns_above_the_setting(self, tenant, owner):
        client, _ = staff_client(tenant)
        suppressed_row()

        html = client.get(
            reverse("admin:tenant_tenant_change", args=[tenant.pk])
        ).content.decode()

        assert (
            "Your store&#x27;s alerts are not reaching o***@s***.test" in html
        )

    def test_the_platforms_own_row_names_no_inbox(self):
        """On ``public`` the platform's own ``Tenant`` row can be bound (a
        request to the platform's host): its addresses are no store's
        inboxes, so nothing is reported and the lift is not offered."""
        public = Tenant.objects.filter(
            schema_name=get_public_schema_name()
        ).first() or store_tenant(get_public_schema_name())
        Tenant.objects.filter(pk=public.pk).update(contact_email=STORE_INBOX)
        public.refresh_from_db()
        row = suppressed_row()
        previous = bind_store_tenant(public)
        try:
            assert bound_tenant() == public
            assert inboxes.named_by(row) == ()
            assert inboxes.inbox_of(row) is None
        finally:
            unbind_store_tenant(previous)

    def test_no_warning_without_a_suppressed_inbox(self, tenant, owner):
        client, _ = staff_client(tenant)
        suppressed_row(SHOPPER)
        suppressed_row(
            "owner-emails-store@example.com",
            scope=EmailSuppression.Scope.MARKETING,
        )

        dashboard = client.get(reverse("admin:index")).content.decode()
        profile = client.get(
            reverse("admin:tenant_tenant_change", args=[tenant.pk])
        ).content.decode()

        assert "alerts are not reaching" not in dashboard
        assert "alerts are not reaching" not in profile


class TestLiftAndTest:
    def test_it_lifts_at_resend_then_here_then_tests(
        self, tenant, owner, resend, settings
    ):
        delete, post = resend
        client, user = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()

        response = lift_via_admin(client, row)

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

    def test_it_lifts_every_hold_of_the_address_in_the_store(
        self, tenant, owner, resend
    ):
        """The store's mail goes through one team, whose list the address
        left: its other holds (another team's, a complaint's) go too."""
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()
        others = [
            suppressed_row(team=EmailSuppression.Team.OWN),
            suppressed_row(scope=EmailSuppression.Scope.MARKETING),
        ]
        kept = suppressed_row(SHOPPER)

        lift_via_admin(client, row)

        assert list(EmailSuppression.objects.values_list("pk", flat=True)) == [
            kept.pk
        ]
        assert sorted(
            LogEntry.objects.filter(action_flag=DELETION).values_list(
                "object_id", flat=True
            )
        ) == sorted(str(each.pk) for each in [row, *others])

    @pytest.mark.parametrize(
        "answer",
        [
            resend_answer(500, {"name": "application_error"}),
            resend_answer(422, {"name": "validation_error"}),
            resend_answer(200, {"object": "suppression", "id": "s_1"}),
            resend_answer(200, {"deleted": False}),
            resend_answer(404, b"<html><h1>404 Not Found</h1></html>"),
            resend_answer(404, b""),
            resend_answer(404, {"name": "method_not_allowed"}),
        ],
        ids=[
            "500",
            "422",
            "no-confirmation",
            "deleted-false",
            "404-a-page",
            "404-empty",
            "404-another-error",
        ],
    )
    def test_anything_but_resends_confirmation_keeps_the_row(
        self, tenant, owner, resend, answer
    ):
        delete, post = resend
        delete.return_value = answer
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()

        response = lift_via_admin(client, row)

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
        delete.return_value = resend_answer(
            404, {"name": "not_found", "message": "Suppression not found"}
        )
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()

        response = lift_via_admin(client, row)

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
        row = suppressed_row()

        with caplog.at_level("DEBUG"):
            lift_via_admin(client, row)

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
        row = suppressed_row()

        with (
            mock.patch(
                "emails.transport.EmailMultiAlternatives.send",
                side_effect=smtplib.SMTPRecipientsRefused(
                    {STORE_INBOX: (550, b"no such user")}
                ),
            ),
            caplog.at_level("DEBUG"),
        ):
            response = lift_via_admin(client, row)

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
        row = suppressed_row()
        EmailInboxNotice.objects.create(
            address_hash=row.address_hash,
            recipient_hash=optout.address_hash(OWNER_ACCOUNT),
            notified_at=timezone.now() - timedelta(hours=1),
        )

        with mock.patch(
            "emails.transport.EmailMultiAlternatives.send",
            side_effect=smtplib.SMTPRecipientsRefused(
                {STORE_INBOX: (550, b"no such user")}
            ),
        ):
            response = lift_via_admin(client, row)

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
        ) == (
            row.address_hash,
            row.recipient_masked,
            row.reason,
            row.scope,
            "",
            None,
        )
        refused = (
            f"{INBOX_MASKED} refused the test email, so it is suppressed "
            "again. The email log has the reason."
        )
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            refused
        ]
        send_staff_alert()
        assert notices() == []

    @pytest.mark.parametrize(
        "failure",
        ["resend-422", "resend-403", "smtp-auth", "smtp-sender"],
    )
    def test_a_failure_not_about_the_address_leaves_it_lifted(
        self, tenant, owner, resend, settings, failure
    ):
        """Refused for good, but not the address: Resend's errors are about
        the request (it accepts a suppressed address and reports it by
        event), an SMTP 535 is the relay's credentials, a 550 for the
        sender is the sender. Nothing says the inbox is dead."""
        _delete, post = resend
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()
        smtp = {
            "smtp-auth": smtplib.SMTPAuthenticationError(535, b"bad login"),
            "smtp-sender": smtplib.SMTPSenderRefused(
                550, b"not allowed", "noreply@platform.test"
            ),
        }
        if failure in smtp:
            settings.EMAIL_TRANSPORT = "smtp"
            send = mock.patch(
                "emails.transport.EmailMultiAlternatives.send",
                side_effect=smtp[failure],
            )
        else:
            status = {"resend-422": 422, "resend-403": 403}[failure]
            post.return_value = resend_answer(
                status, {"name": "validation_error"}
            )
            send = nullcontext()

        with send:
            response = lift_via_admin(client, row)

        assert not EmailSuppression.objects.exists()
        not_sent = (
            f"{INBOX_MASKED} was lifted, but the test email could not be "
            "sent. The email log has the reason."
        )
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            not_sent
        ]

    def test_a_refusal_puts_back_a_hold_for_every_email(
        self, tenant, owner, resend, settings
    ):
        """A complaint about the inbox arrived while its test was in
        flight: its marketing-only hold blocks no alert, so the refusal
        still puts back a hold for every email beside it, and the warning
        returns."""
        settings.EMAIL_TRANSPORT = "smtp"
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()

        def complaint_then_refusal(*args, **kwargs):
            suppression.suppress(
                alert_log(),
                reason=suppression.Reason.COMPLAINT,
                scope=suppression.Scope.MARKETING,
                team=TEAM,
                occurred_at=timezone.now(),
            )
            raise smtplib.SMTPRecipientsRefused(
                {STORE_INBOX: (550, b"no such user")}
            )

        with mock.patch(
            "emails.transport.EmailMultiAlternatives.send",
            side_effect=complaint_then_refusal,
        ):
            lift_via_admin(client, row)

        assert sorted(
            EmailSuppression.objects.values_list("team", "scope")
        ) == [
            ("", EmailSuppression.Scope.ALL),
            (TEAM, EmailSuppression.Scope.MARKETING),
        ]
        [warning] = inboxes.suppressed(tenant)
        assert warning.suppression.scope == EmailSuppression.Scope.ALL

    def test_a_test_that_fails_for_now_leaves_it_lifted(
        self, tenant, owner, resend, settings
    ):
        settings.EMAIL_TRANSPORT = "smtp"
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()

        with mock.patch(
            "emails.transport.EmailMultiAlternatives.send",
            side_effect=smtplib.SMTPRecipientsRefused(
                {STORE_INBOX: (451, b"try again later")}
            ),
        ):
            response = lift_via_admin(client, row)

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
        row = suppressed_row()
        before = timezone.now()

        lift_via_admin(client, row)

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

    @pytest.mark.parametrize("change", ["renewed", "another-hold", "lifted"])
    def test_a_hold_that_changed_since_the_dialog_opened_is_not_lifted(
        self, tenant, owner, resend, change
    ):
        """The address bounced again, or another team's event or a removal
        changed its holds, after the staff member opened the dialog: the
        confirmation is about holds that are gone, so nothing is lifted and
        the provider is not asked."""
        delete, post = resend
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        shown = suppressed_row()
        dialog = lift_dialog(client, shown)
        match change:
            case "renewed":
                suppression.suppress(
                    alert_log(),
                    reason=suppression.Reason.HARD_BOUNCE,
                    scope=suppression.Scope.ALL,
                    team=TEAM,
                    occurred_at=shown.held_since + timedelta(seconds=1),
                )
            case "another-hold":
                suppressed_row(team=EmailSuppression.Team.OWN)
            case "lifted":
                other = suppressed_row(scope=EmailSuppression.Scope.MARKETING)
                dialog = lift_dialog(client, shown)
                other.delete()

        response = lift_via_admin(client, shown, dialog)

        assert response.headers["HX-Redirect"] == reverse(
            "admin:emails_emailsuppression_change", args=[shown.pk]
        )
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            CHANGED
        ]
        delete.assert_not_called()
        post.assert_not_called()
        assert EmailSuppression.objects.filter(pk=shown.pk).exists()
        assert not EmailSuppressionRemoval.objects.exists()

    def test_the_dialog_shows_the_holds_it_confirms(
        self, tenant, owner, resend
    ):
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()

        assert lift_dialog(client, row)["version"] == lift.holds_version(
            row.address_hash
        )

    @pytest.mark.parametrize(
        "error",
        [lift.HoldChanged, LockWaitRanOut("emails:suppression:x")],
        ids=["changed", "lock-wait"],
    )
    def test_the_admin_says_a_changed_address_was_not_lifted(
        self, tenant, owner, resend, error
    ):
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()

        with mock.patch("emails.lift.lift", side_effect=error):
            response = lift_via_admin(client, row)

        assert response.headers["HX-Redirect"] == reverse(
            "admin:emails_emailsuppression_change", args=[row.pk]
        )
        assert [str(m) for m in get_messages(response.wsgi_request)] == [
            CHANGED
        ]

    def test_an_address_another_schema_suppresses_is_refused(
        self, tenant, owner, resend, held_elsewhere, settings
    ):
        delete, post = resend
        settings.EMAIL_TEST_SENDS_PER_HOUR = 1
        held_elsewhere.return_value = True
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()

        response = lift_via_admin(client, row)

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
        lift_via_admin(client, row)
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

        lift_via_admin(client, suppressed_row())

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

        lift_via_admin(client, suppressed_row())

        assert delete.call_args.kwargs["headers"] == {
            "Authorization": "Bearer re_store_key"
        }

    def test_over_smtp_there_is_no_provider_list_to_lift(
        self, tenant, owner, resend, settings
    ):
        delete, _post = resend
        settings.EMAIL_TRANSPORT = "smtp"
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)

        lift_via_admin(client, suppressed_row())

        delete.assert_not_called()
        assert not EmailSuppression.objects.exists()
        [test] = mail.outbox
        assert test.to == [STORE_INBOX]

    def test_a_shoppers_row_cannot_be_lifted(self, tenant, owner, resend):
        delete, _post = resend
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row(SHOPPER)

        # The holds' current version: the confirmation itself is refused.
        dialog = {**DIALOG, "version": lift.holds_version(row.address_hash)}

        response = lift_via_admin(client, row, dialog)

        assert response.status_code == 403
        delete.assert_not_called()
        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    def test_staff_may_not_lift(self, tenant, owner, resend):
        delete, _post = resend
        client, _ = staff_client(tenant, TenantMembershipRole.STAFF)
        row = suppressed_row()

        # The holds' current version: the confirmation itself is refused.
        dialog = {**DIALOG, "version": lift.holds_version(row.address_hash)}

        response = lift_via_admin(client, row, dialog)

        assert response.status_code == 403
        delete.assert_not_called()
        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    def test_it_spends_the_test_allowance_before_resend(
        self, tenant, owner, resend, settings
    ):
        delete, _post = resend
        settings.EMAIL_TEST_SENDS_PER_HOUR = 0
        client, _ = staff_client(tenant, TenantMembershipRole.OWNER)
        row = suppressed_row()

        lift_via_admin(client, row)

        delete.assert_not_called()
        assert EmailSuppression.objects.filter(pk=row.pk).exists()
