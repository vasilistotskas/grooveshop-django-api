"""The tenant admin shows the platform's Google Data Manager service account
beside the store's three Google Ads ids, so the store knows whom to add as a
user in Google Ads (``docs/google-ads-data-manager.md``). Without that step
Google answers 403 for every order."""

from __future__ import annotations

import json

import pytest
from django.contrib.admin import site as admin_site

from tenant.credentials import google_data_manager_service_account_email
from tenant.models import Tenant
from tests.unit.tenant.test_admin_self_service import (
    _request,
    _store_operator,
    _superuser,
)
from tests.utils.staff import store_tenant

EMAIL = "data-manager@project.iam.gserviceaccount.com"
PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----not-a-real-key"
KEY_JSON = json.dumps(
    {
        "type": "service_account",
        "client_email": EMAIL,
        "private_key": PRIVATE_KEY,
    }
)
COLUMN = "display_google_ads_service_account"
IDS = (
    "google_ads_customer_id",
    "google_ads_login_customer_id",
    "google_ads_purchase_conversion_action_id",
)


class TestTheEmailOfTheKey:
    def test_it_is_the_client_email(self, settings):
        settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON = KEY_JSON

        assert google_data_manager_service_account_email() == EMAIL

    @pytest.mark.parametrize(
        "key",
        [
            "",
            "not json",
            "[1, 2]",
            "{}",
            '{"client_email": 7}',
        ],
        ids=[
            "empty",
            "not json",
            "not an object",
            "no email",
            "email not a string",
        ],
    )
    def test_there_is_none_without_a_service_account_key(self, settings, key):
        settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON = key

        assert google_data_manager_service_account_email() == ""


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
        self, tenant, settings
    ):
        settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON = KEY_JSON
        fields = self._marketing_fields(_request(_superuser()), tenant)

        at = fields.index(IDS[0])
        assert fields[at : at + 4] == [*IDS, COLUMN]

    def test_a_store_role_sees_it_too_and_cannot_edit_it(
        self, tenant, settings, bind_tenant_and_schema
    ):
        settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON = KEY_JSON
        bind_tenant_and_schema(tenant)
        request = _request(_store_operator(tenant))

        assert COLUMN in self._marketing_fields(request, tenant)
        assert COLUMN in self._admin().get_readonly_fields(request, tenant)
        # The ids are read-only for the store and still on its page: it sees
        # whether reporting is configured.
        assert set(IDS) <= set(self._marketing_fields(request, tenant))
        assert set(IDS) <= set(
            self._admin().get_readonly_fields(request, tenant)
        )

    def test_the_column_is_the_email_and_never_the_key(self, tenant, settings):
        settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON = KEY_JSON

        assert self._admin().display_google_ads_service_account(tenant) == (
            EMAIL
        )

    def test_without_a_key_there_is_no_row(self, tenant, settings):
        settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON = ""
        request = _request(_superuser())

        fields = self._marketing_fields(request, tenant)

        assert COLUMN not in fields
        assert all(ids in fields for ids in IDS)
