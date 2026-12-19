"""The admin's side of a suppressed store inbox (django#1130): the dashboard
and store-profile alerts, and the suppression list's column."""

from __future__ import annotations

import pytest
from django.urls import reverse
from django_tenants.utils import get_public_schema_name

from emails import inboxes
from emails.models import (
    EmailLog,
    EmailSuppression,
)
from emails.send import Status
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
    INBOX_MASKED,
    SHOPPER,
    STAFF_ALERT,
    suppressed_row,
)

pytestmark = pytest.mark.django_db


class TestTheAdminShowsIt:
    def test_the_suppression_list_names_the_inbox_setting(self, tenant, owner):
        """The inbox's row names the setting; a shopper's row names none."""
        client, _ = staff_client(tenant)
        suppressed_row()
        suppressed_row(SHOPPER)

        html = client.get(
            reverse("admin:emails_emailsuppression_changelist")
        ).content.decode()

        assert "Your store&#x27;s alerts" in html
        assert html.count("Contact Email") == 1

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
        assert "The platform has been told" in html

    def test_an_inbox_two_teams_hold_is_one_warning(self, tenant, owner):
        client, _ = staff_client(tenant)
        suppressed_row(team=EmailSuppression.Team.OWN)
        suppressed_row()

        html = client.get(reverse("admin:index")).content.decode()

        assert html.count("alerts are not reaching o***@s***.test") == 1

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
        inboxes, so nothing is reported."""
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
