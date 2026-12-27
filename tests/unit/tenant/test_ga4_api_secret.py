"""``Tenant.ga4_api_secret``: the store's Measurement Protocol API secret.

It is stored like ``meta_capi_access_token``: encrypted at rest, left out of
the history snapshots, editable by the store's own operators, never served
to a storefront, and read through ``credentials.py`` with no platform
fallback.
"""

from __future__ import annotations

import json

import pytest
from django.db import connection

from core.db.encrypted_fields import EncryptedCharField, decrypt_value
from settings.store_settings import EXTRA_SETTINGS_DEFAULTS
from tenant.admin.tenant import TenantAdmin
from tenant.credentials import tenant_ga4_api_secret
from tenant.models import Tenant
from tenant.role_scopes import TENANT_SELF_EDITABLE_FIELDS
from tenant.serializers import TenantAdminSerializer, TenantConfigSerializer
from tests.utils.staff import store_tenant

SECRET = "ga4-secret-not-a-real-one"


def _raw(tenant: Tenant, column: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT {column} FROM tenant_tenant WHERE id = %s",
            [tenant.pk],
        )
        return cursor.fetchone()[0]


class TestStoredLikeTheMetaToken:
    def test_the_field_is_encrypted(self) -> None:
        field = Tenant._meta.get_field("ga4_api_secret")
        assert isinstance(field, EncryptedCharField)
        assert field.db_default == ""

    @pytest.mark.django_db
    def test_the_column_holds_ciphertext_not_the_secret(self) -> None:
        tenant = store_tenant("ga4_at_rest", ga4_api_secret=SECRET)

        stored = _raw(tenant, "ga4_api_secret_encrypted")

        assert stored
        assert SECRET not in stored
        assert decrypt_value(stored) == SECRET
        assert Tenant.objects.get(pk=tenant.pk).ga4_api_secret == SECRET

    @pytest.mark.django_db
    def test_a_store_without_one_reads_empty(self) -> None:
        tenant = store_tenant("ga4_none")

        assert _raw(tenant, "ga4_api_secret_encrypted") == ""
        assert Tenant.objects.get(pk=tenant.pk).ga4_api_secret == ""

    def test_the_secret_never_reaches_the_history_table(self) -> None:
        history_fields = {
            f.name for f in Tenant.history.model._meta.get_fields()
        }

        assert "ga4_api_secret" not in history_fields
        assert "ga_tracking_id" in history_fields


class TestNeverServedToAStorefront:
    def test_the_storefront_config_has_no_such_field(self) -> None:
        assert "ga4_api_secret" not in TenantConfigSerializer().fields
        assert "ga_tracking_id" in TenantConfigSerializer().fields

    @pytest.mark.django_db
    def test_the_storefront_config_never_holds_the_value(self) -> None:
        tenant = store_tenant("ga4_config", ga4_api_secret=SECRET)

        body = json.dumps(TenantConfigSerializer(tenant).data, default=str)

        assert SECRET not in body

    def test_the_platform_operators_serializer_has_it(self) -> None:
        assert "ga4_api_secret" in TenantAdminSerializer.Meta.fields


class TestWhoEditsIt:
    def test_it_sits_beside_the_tracking_id_in_the_marketing_tab(self) -> None:
        marketing = next(
            options["fields"]
            for title, options in TenantAdmin.fieldsets
            if str(title) == "Marketing"
        )

        assert (
            marketing.index("ga4_api_secret")
            == marketing.index("ga_tracking_id") + 1
        )

    def test_the_stores_own_operators_may_edit_it(self) -> None:
        assert "ga4_api_secret" in TENANT_SELF_EDITABLE_FIELDS

    @pytest.mark.assert_english
    def test_the_admin_help_says_where_the_owner_creates_it(self) -> None:
        field = Tenant._meta.get_field("ga4_api_secret")
        assert hasattr(field, "help_text")
        help_text = str(getattr(field, "help_text", ""))

        assert "Measurement Protocol API secrets" in help_text


class TestReader:
    @pytest.mark.django_db
    def test_reads_the_bound_stores_secret(self, bind_tenant) -> None:
        bind_tenant(store_tenant("ga4_read", ga4_api_secret=SECRET))

        assert tenant_ga4_api_secret() == SECRET

    @pytest.mark.django_db
    def test_no_platform_fallback(self, bind_tenant, settings) -> None:
        settings.GA4_API_SECRET = "platform-secret"
        bind_tenant(store_tenant("ga4_unset"))

        assert tenant_ga4_api_secret() == ""

    def test_no_bound_store_reads_empty(self, bind_tenant) -> None:
        bind_tenant(None)

        assert tenant_ga4_api_secret() == ""


def test_the_server_side_switch_is_off_by_default() -> None:
    row = next(
        entry
        for entry in EXTRA_SETTINGS_DEFAULTS
        if entry["name"] == "GA4_MEASUREMENT_PROTOCOL_ENABLED"
    )

    assert row["type"] == "bool"
    assert row["value"] is False
