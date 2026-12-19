"""The platform operators' notice about a store's suppressed inbox
(django#1130): sent from ``public`` to ``settings.ADMINS``, naming the store
and linking to its platform page, its hold and the provider's suppressions
page, never with the address."""

from __future__ import annotations

from unittest import mock

import pytest
from django.conf import settings
from django.core import mail
from django.urls import reverse
from django.utils import translation
from django.utils.html import escape
from django.utils.translation import gettext

from emails import events, optout
from emails import tasks as email_tasks
from emails.models import EmailLog, EmailSuppression
from emails.resend import DASHBOARD_SUPPRESSIONS_URL
from emails.status import Status
from settings.application import ROOT_URLCONF
from settings.database import PUBLIC_SCHEMA_URLCONF
from tenant.models import Tenant, TenantDomain
from tests.integration.emails.conftest import STORE_INBOX
from tests.utils.store_inboxes import (
    PLATFORM_OPERATOR,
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
    def test_the_notice_names_the_store_and_links_without_the_address(
        self, tenant
    ):
        TenantDomain.objects.create(
            tenant=tenant, domain="acme.example", is_primary=True
        )
        _bounce(tenant, alert_log(), "m1", at="2026-11-02T10:00:00.000Z")

        email_tasks.tell_platform_inbox_suppressed.run(
            optout.address_hash(STORE_INBOX)
        )

        [notice] = platform_notices()
        assert notice.to == [PLATFORM_OPERATOR]
        with translation.override(settings.LANGUAGE_CODE):
            subject = gettext(
                "[{site}] {store}: the store's alerts are not reaching "
                "{address}"
            )
            setting = str(Tenant._meta.get_field("contact_email").verbose_name)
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
        html = notice.alternatives[0].content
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


class TestThisReleaseQueuesNoNotice:
    """The notices' tasks are registered and nothing queues them yet: a
    worker of the release before drops a task name it does not know while
    the two roll side by side (``emails.inboxes``)."""

    @pytest.fixture
    def queued(self):
        with (
            mock.patch.object(
                email_tasks.tell_owners_inbox_suppressed, "apply_async"
            ) as owners,
            mock.patch.object(
                email_tasks.tell_platform_inbox_suppressed, "apply_async"
            ) as platform,
        ):
            yield owners, platform

    def test_a_suppressed_inbox_queues_no_task(self, tenant, owner, queued):
        _bounce(tenant, alert_log(), "m1", at="2026-11-02T10:00:00.000Z")

        assert EmailSuppression.objects.filter(
            scope=EmailSuppression.Scope.ALL
        ).exists()
        assert [each.call_count for each in queued] == [0, 0]

    def test_a_skipped_alert_queues_no_task(self, tenant, owner, queued):
        suppressed_row()

        deliveries = send_staff_alert()

        assert Status.SKIPPED_SUPPRESSED in [d.status for d in deliveries]
        assert [each.call_count for each in queued] == [0, 0]
