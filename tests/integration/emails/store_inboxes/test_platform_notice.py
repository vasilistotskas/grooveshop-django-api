"""The platform operators' notice about a store's suppressed inbox
(django#1130): sent once per hold, from ``public``, to ``settings.ADMINS``,
naming the store and linking to its platform page, its hold and the
provider's suppressions page, never with the address."""

from __future__ import annotations

import smtplib
from datetime import timedelta

import pytest
from celery.exceptions import Retry
from django.conf import settings
from django.core import mail
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.html import escape
from django.utils.translation import gettext

from emails import events, optout
from emails import tasks as email_tasks
from emails.models import EmailLog, EmailSuppression
from emails.resend import DASHBOARD_SUPPRESSIONS_URL
from settings.application import ROOT_URLCONF
from settings.database import PUBLIC_SCHEMA_URLCONF
from tenant.models import Tenant, TenantDomain
from tests.integration.emails.conftest import STORE_INBOX
from tests.utils.celery import retry_signature
from tests.utils.dispatch import apply_in
from tests.utils.emails import fails_for
from tests.utils.mail import multipart_email
from tests.utils.model_fields import model_field
from tests.utils.store_inboxes import (
    PLATFORM_OPERATOR,
    SHOPPER,
    TEAM,
    alert_log,
    platform_notices,
    provider_event,
    send_staff_alert,
    suppressed_row,
)

pytestmark = pytest.mark.django_db

BOUNCE = {"bounce": {"type": "Permanent"}}


def _link(name: str, pk: int, urlconf: str) -> str:
    """The page as the notice links it: in the platform's language, the
    operators' (``emails.declare.operator_alert``)."""
    with translation.override(settings.LANGUAGE_CODE):
        return reverse(name, urlconf=urlconf, args=[pk])


def _bounce(tenant, log: EmailLog, svix_id: str, *, at: str) -> None:
    payload = provider_event(log, "email.bounced", tenant.schema_name, **BOUNCE)
    payload["created_at"] = at
    events.process(svix_id, payload, team=TEAM)


class TestTheOperatorsAreTold:
    def test_a_suppressed_inbox_tells_the_operators_once(self, tenant):
        TenantDomain.objects.create(
            tenant=tenant, domain="acme.example", is_primary=True
        )
        log = alert_log()

        _bounce(tenant, log, "m1", at="2026-11-02T10:00:00.000Z")
        _bounce(tenant, log, "m2", at="2026-11-02T11:00:00.000Z")

        [notice] = platform_notices()
        assert notice.to == [PLATFORM_OPERATOR]
        with translation.override(settings.LANGUAGE_CODE):
            subject = gettext(
                "[{site}] {store}: the store's alerts are not reaching "
                "{address}"
            )
            setting = str(model_field(Tenant, "contact_email").verbose_name)
            team = gettext("The platform's team at the email provider")
        assert notice.subject.endswith(
            subject.split("] ", 1)[1].format(
                store="Acme Gadgets", address="o***@s***.test"
            )
        )
        row = EmailSuppression.objects.get()
        store_page = _link(
            "platform_admin:tenant_tenant_change",
            tenant.pk,
            PUBLIC_SCHEMA_URLCONF,
        )
        hold_page = _link(
            "admin:emails_emailsuppression_change", row.pk, ROOT_URLCONF
        )
        [(html, _mimetype)] = multipart_email(notice).alternatives
        for part in (notice.body, html):
            assert f"https://api.shop.example{store_page}" in part
            assert f"https://api.acme.example{hold_page}" in part
            assert DASHBOARD_SUPPRESSIONS_URL in part
            assert escape(setting) in part or setting in part
            assert escape(team) in part or team in part
        for part in (notice.subject, notice.body, html):
            assert STORE_INBOX not in part

    @pytest.mark.parametrize(
        ("team", "named"),
        [
            (
                EmailSuppression.Team.PLATFORM,
                "The platform's team at the email provider",
            ),
            (
                EmailSuppression.Team.OWN,
                "The team at the email provider of the store's own sending key",
            ),
            (
                "",
                (
                    "Unknown team: remove the address on either team's "
                    "suppressions page at the email provider"
                ),
            ),
            (
                EmailSuppression.Team.NONE,
                "No provider: delete the hold in the store's admin",
            ),
        ],
        ids=["platform", "own", "unknown", "no-provider"],
    )
    def test_the_notice_names_the_team_whose_page_lifts_the_hold(
        self, tenant, team, named
    ):
        """The provider's suppressions page opens on the team chosen in its
        dashboard, so the notice names the team that holds the address: a
        store's own team is the one its own sending key is in."""
        suppressed_row(team=team)

        email_tasks.tell_platform_inbox_suppressed.run(
            optout.address_hash(STORE_INBOX)
        )

        [notice] = platform_notices()
        with translation.override(settings.LANGUAGE_CODE):
            line = f"{gettext('Held by')}: {gettext(named)}"
        assert line in notice.body.splitlines()

    def test_every_team_that_holds_it_is_named(self, tenant):
        suppressed_row(team=EmailSuppression.Team.OWN)
        suppressed_row()

        email_tasks.tell_platform_inbox_suppressed.run(
            optout.address_hash(STORE_INBOX)
        )

        [notice] = platform_notices()
        with translation.override(settings.LANGUAGE_CODE):
            line = "{}: {}, {}".format(
                gettext("Held by"),
                gettext(
                    "The team at the email provider of the store's own "
                    "sending key"
                ),
                gettext("The platform's team at the email provider"),
            )
        assert line in notice.body.splitlines()

    def test_a_skip_does_not_tell_them_again(self, tenant):
        suppressed_row()

        send_staff_alert()

        assert platform_notices() == []

    def test_a_complaint_tells_nobody(self, tenant):
        log = alert_log()

        events.process(
            "m1",
            provider_event(log, "email.complained", tenant.schema_name),
            team=TEAM,
        )

        assert platform_notices() == []

    def test_a_shoppers_bounce_tells_nobody(self, tenant):
        _bounce(tenant, alert_log(SHOPPER), "m1", at="2026-11-02T10:00:00.000Z")

        assert EmailSuppression.objects.count() == 1
        assert mail.outbox == []


class TestTheTask:
    """It reads the holds again in the store's schema."""

    def _run(self) -> str:
        return email_tasks.tell_platform_inbox_suppressed.run(
            optout.address_hash(STORE_INBOX)
        )

    def test_a_removed_hold_sends_nothing(self, tenant):
        assert self._run() == "lifted"
        assert mail.outbox == []

    def test_a_marketing_only_hold_sends_nothing(self, tenant):
        suppressed_row(scope=EmailSuppression.Scope.MARKETING)

        assert self._run() == "lifted"
        assert mail.outbox == []

    def test_an_address_the_store_no_longer_names_sends_nothing(self, tenant):
        suppressed_row()
        type(tenant).objects.filter(pk=tenant.pk).update(
            contact_email="new@store.test"
        )
        tenant.refresh_from_db()

        assert self._run() == "not_an_inbox"
        assert mail.outbox == []

    def test_the_date_is_the_oldest_holds(self, tenant):
        older = suppressed_row(team=EmailSuppression.Team.OWN)
        EmailSuppression.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(days=3)
        )
        suppressed_row()

        assert self._run() == "sent"
        [notice] = platform_notices()
        hold_page = _link(
            "admin:emails_emailsuppression_change", older.pk, ROOT_URLCONF
        )
        assert f"https://api.shop.example{hold_page}" in notice.body


#: A second operator, after ``PLATFORM_OPERATOR`` in ``settings.ADMINS``.
SECOND_OPERATOR = "oncall@platform.test"


class TestEachOperatorIsToldOnItsOwn:
    """One operator's mailbox never keeps the notice from another: the
    failure is raised once every operator was tried (``send_email``), so a
    transient one's retry sends it to that operator alone."""

    @pytest.fixture(autouse=True)
    def _two_operators(self, settings):
        settings.ADMINS = [PLATFORM_OPERATOR, SECOND_OPERATOR]

    def _task(self, tenant, args=None):
        return apply_in(
            tenant,
            email_tasks.tell_platform_inbox_suppressed,
            args or [optout.address_hash(STORE_INBOX)],
            task_id="notice",
        )

    def _sent_to(self) -> list[list[str]]:
        return [
            m.to
            for m in mail.outbox
            if m.to in ([PLATFORM_OPERATOR], [SECOND_OPERATOR])
        ]

    def test_a_refused_operator_does_not_keep_it_from_the_next(self, tenant):
        suppressed_row()
        refused = smtplib.SMTPRecipientsRefused(
            {PLATFORM_OPERATOR: (550, b"no such user")}
        )

        with (
            fails_for(PLATFORM_OPERATOR, refused, times=1),
            pytest.raises(smtplib.SMTPRecipientsRefused),
        ):
            email_tasks.tell_platform_inbox_suppressed.run(
                optout.address_hash(STORE_INBOX)
            )

        assert self._sent_to() == [[SECOND_OPERATOR]]

    def test_the_retry_of_a_transient_failure_tells_that_operator_alone(
        self, tenant
    ):
        suppressed_row()
        with (
            fails_for(PLATFORM_OPERATOR, ConnectionError("down"), times=1),
            pytest.raises(Retry) as retried,
        ):
            self._task(tenant)
        assert self._sent_to() == [[SECOND_OPERATOR]]

        retry = self._task(tenant, retry_signature(retried.value).args)

        assert retry.get() == "sent, sent"
        assert self._sent_to() == [[SECOND_OPERATOR], [PLATFORM_OPERATOR]]
