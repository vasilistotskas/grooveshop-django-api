"""The tenant admin shows the platform's Google Data Manager service account
beside the store's three Google Ads ids, so the store knows whom to add as a
user in Google Ads (``docs/google-ads-data-manager.md``). Without that step
Google answers 403 for every order."""

from __future__ import annotations

import pytest
from django.contrib.admin import site as admin_site

from google_ads_dm import client as google_ads_dm_client
from tenant.models import Tenant
from tests.unit.tenant.test_admin_self_service import (
    _request,
    _store_operator,
    _superuser,
)
from tests.utils.google_ads import (
    SERVICE_ACCOUNT_EMAIL,
    SUBJECT_TOKEN,
    write_credential_configuration,
)
from tests.utils.staff import store_tenant

COLUMN = "display_google_ads_service_account"
IDS = (
    "google_ads_customer_id",
    "google_ads_login_customer_id",
    "google_ads_purchase_conversion_action_id",
)


@pytest.fixture
def platform_credentials(tmp_path, settings):
    """The platform's credential configuration is set."""
    settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE = (
        write_credential_configuration(tmp_path)
    )
    google_ads_dm_client._credentials.cache_clear()
    yield
    google_ads_dm_client._credentials.cache_clear()


@pytest.mark.django_db
class TestTheTenantAdminShowsIt:
    @pytest.fixture
    def tenant(self, db):
        return store_tenant("gads_account_store")

    def _admin(self):
        return admin_site._registry[Tenant]

    def _marketing_fields(self, request, tenant):
        (fields,) = [
            options["fields"]
            for name, options in self._admin().get_fieldsets(request, tenant)
            if str(name) == "Marketing"
        ]
        return fields

    def test_it_follows_the_three_ids_for_the_platform_operator(
        self, tenant, platform_credentials
    ):
        fields = self._marketing_fields(_request(_superuser()), tenant)

        at = fields.index(IDS[0])
        assert fields[at : at + 4] == [*IDS, COLUMN]

    def test_a_store_role_sees_it_too_and_cannot_edit_it(
        self, tenant, platform_credentials, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(tenant)
        request = _request(_store_operator(tenant))

        assert COLUMN in self._marketing_fields(request, tenant)
        assert COLUMN in self._admin().get_readonly_fields(request, tenant)
        # The ids are the platform's: the store sees whether they are set.
        shown = self._marketing_fields(request, tenant)
        assert set(IDS).isdisjoint(shown)
        assert "display_google_ads_linked" in shown
        assert set(IDS) <= set(
            self._admin().get_readonly_fields(request, tenant)
        )

    def test_the_column_is_the_email_the_configuration_impersonates(
        self, tenant, platform_credentials
    ):
        column = self._admin().display_google_ads_service_account(tenant)

        assert column == SERVICE_ACCOUNT_EMAIL
        assert SUBJECT_TOKEN not in column

    def test_without_a_configuration_there_is_no_row(self, tenant, settings):
        settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE = ""
        request = _request(_superuser())

        fields = self._marketing_fields(request, tenant)

        assert COLUMN not in fields
        assert all(ids in fields for ids in IDS)
