"""The admin's side of a suppressed store inbox (django#1130): which row is
one of the store's inboxes."""

from __future__ import annotations

import pytest
from django_tenants.utils import get_public_schema_name

from emails import inboxes
from tenant.membership import bound_tenant
from tenant.models import Tenant
from tests.integration.emails.conftest import STORE_INBOX
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_inboxes import (
    suppressed_row,
)

pytestmark = pytest.mark.django_db


class TestTheAdminShowsIt:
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
