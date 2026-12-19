"""The platform admin's tenant page shows the Google Data Manager service
account to add as a user in Google Ads, and only while the platform has one
(``docs/google-ads-data-manager.md``)."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from rest_framework import status

from google_ads_dm import client as google_ads_dm_client
from tests.utils.google_ads import (
    SERVICE_ACCOUNT_EMAIL,
    SUBJECT_TOKEN,
    write_credential_configuration,
)
from tests.utils.staff import store_tenant
from user.factories import UserAccountFactory

#: The admin renders in the store language, Greek by default.
LABEL = "Προσθέστε αυτό το email ως χρήστη στο Google Ads"


@override_settings(ROOT_URLCONF="tenant.urls_public")
class TestTheTenantPageShowsTheServiceAccount(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = UserAccountFactory(is_staff=True, is_superuser=True)
        cls.store = store_tenant("gads_account_page")

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.configuration = write_credential_configuration(
            Path(directory.name)
        )
        google_ads_dm_client._credentials.cache_clear()
        self.addCleanup(google_ads_dm_client._credentials.cache_clear)

    def _page(self) -> str:
        client = Client()
        client.force_login(
            self.user, backend="tenant.auth_backends.PlatformStaffBackend"
        )
        response = client.get(
            reverse("platform_admin:tenant_tenant_change", args=[self.store.pk])
        )
        assert response.status_code == status.HTTP_200_OK
        return response.content.decode()

    def test_the_email_is_on_the_page_and_the_token_is_not(self):
        with self.settings(
            GOOGLE_DATA_MANAGER_CREDENTIALS_FILE=self.configuration
        ):
            html = self._page()

        assert SERVICE_ACCOUNT_EMAIL in html
        assert LABEL in html
        assert SUBJECT_TOKEN not in html

    def test_without_a_configuration_the_row_is_absent(self):
        with self.settings(GOOGLE_DATA_MANAGER_CREDENTIALS_FILE=""):
            html = self._page()

        assert LABEL not in html
