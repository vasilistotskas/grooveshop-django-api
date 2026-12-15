"""The platform admin's tenant page shows the Google Data Manager service
account to add as a user in Google Ads, and only while the platform has one
(``docs/google-ads-data-manager.md``)."""

from __future__ import annotations

import json

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from rest_framework import status

from tests.utils.staff import store_tenant
from user.models import UserAccount

EMAIL = "data-manager@project.iam.gserviceaccount.com"
#: The admin renders in the store language, Greek by default.
LABEL = "Προσθέστε αυτό το email ως χρήστη στο Google Ads"
PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----not-a-real-key"
KEY_JSON = json.dumps({"client_email": EMAIL, "private_key": PRIVATE_KEY})


@override_settings(ROOT_URLCONF="tenant.urls_public")
class TestTheTenantPageShowsTheServiceAccount(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = UserAccount.objects.create_superuser(
            email="operator@example.com", username="operator", password="x"
        )
        cls.store = store_tenant("gads_account_page")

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

    def test_the_email_is_on_the_page_and_the_key_is_not(self):
        with self.settings(GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON=KEY_JSON):
            html = self._page()

        assert EMAIL in html
        assert LABEL in html
        assert PRIVATE_KEY not in html

    def test_without_a_key_the_row_is_absent(self):
        with self.settings(GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON=""):
            html = self._page()

        assert LABEL not in html
