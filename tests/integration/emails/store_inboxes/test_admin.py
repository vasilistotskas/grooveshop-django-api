"""The admin's side of a suppressed store inbox (django#1130): which row is
one of the store's inboxes."""

from __future__ import annotations

import pytest
from django.urls import reverse
from django_tenants.utils import get_public_schema_name

from emails import inboxes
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
    SHOPPER,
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
