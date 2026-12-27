"""The store's Google Ads ids for the server-side purchase
(``google_ads_dm``): where the Data Manager API ingests the order.

They are not secrets (they are in the Google Ads UI), so they are plain
fields, validated where they are saved and never part of the storefront's
config. They choose which Google Ads account receives the store's purchases
through the platform's one service account, so only platform staff set them;
the store's operators see them read-only.
"""

from __future__ import annotations

import pytest
from django.contrib.admin import site as admin_site
from django.core.exceptions import ValidationError

from settings.store_settings import EXTRA_SETTINGS_DEFAULTS
from tenant.admin.tenant import TenantAdmin
from tenant.enum import TenantMembershipRole
from tenant.models import Tenant
from tenant.models.tenant_rules import validate_google_ads
from tenant.role_scopes import TENANT_SELF_EDITABLE_FIELDS
from tenant.serializers import TenantAdminSerializer, TenantConfigSerializer
from tenant.validators import (
    validate_google_ads_conversion_action_id,
    validate_google_ads_customer_id,
)
from tests.unit.tenant.test_admin_self_service import (
    _request,
    _store_operator,
    _superuser,
)
from tests.utils.staff import store_tenant

FIELDS = (
    "google_ads_customer_id",
    "google_ads_login_customer_id",
    "google_ads_purchase_conversion_action_id",
)


class TestCustomerId:
    @pytest.mark.parametrize("value", ["1234567890", "0000000001"])
    def test_ten_digits_pass(self, value: str) -> None:
        validate_google_ads_customer_id(value)

    @pytest.mark.parametrize(
        "value",
        [
            "123-456-7890",
            "123456789",
            "12345678901",
            "12345678a0",
            "١٢٣٤٥٦٧٨٩٠",
            "1234567890\n",
            " 1234567890",
        ],
    )
    def test_anything_else_is_refused_never_repaired(self, value: str) -> None:
        with pytest.raises(ValidationError):
            validate_google_ads_customer_id(value)


class TestConversionActionId:
    @pytest.mark.parametrize("value", ["1", "987654321", "9" * 20])
    def test_digits_pass(self, value: str) -> None:
        validate_google_ads_conversion_action_id(value)

    @pytest.mark.parametrize(
        "value", ["", "AbC-123", "12.5", "9" * 21, "123\n", "AW-123/abc"]
    )
    def test_a_label_or_anything_else_is_refused(self, value: str) -> None:
        with pytest.raises(ValidationError):
            validate_google_ads_conversion_action_id(value)


class TestTheFieldsEnforceThem:
    @pytest.mark.parametrize(
        "field, value",
        [
            ("google_ads_customer_id", "123-456-7890"),
            ("google_ads_login_customer_id", "12345"),
            ("google_ads_purchase_conversion_action_id", "label"),
        ],
    )
    def test_a_bad_value_is_refused_by_the_field(
        self, field: str, value: str
    ) -> None:
        model_field = Tenant._meta.get_field(field)
        assert hasattr(model_field, "run_validators")
        with pytest.raises(ValidationError) as caught:
            getattr(model_field, "run_validators", lambda _v: None)(value)

        assert caught.value.messages

    @pytest.mark.parametrize("field", FIELDS)
    def test_empty_is_allowed_and_the_database_defaults_it(
        self, field: str
    ) -> None:
        model_field = Tenant._meta.get_field(field)

        assert getattr(model_field, "blank", None) is True
        assert getattr(model_field, "db_default", None) == ""


class TestManagerAccountNeedsTheAccount:
    def test_a_manager_without_its_account_is_refused(self) -> None:
        tenant = Tenant(google_ads_login_customer_id="1234567890")

        with pytest.raises(ValidationError) as caught:
            validate_google_ads(tenant)

        assert list(caught.value.message_dict) == [
            "google_ads_login_customer_id"
        ]

    def test_a_manager_with_its_account_passes(self) -> None:
        validate_google_ads(
            Tenant(
                google_ads_customer_id="1234567890",
                google_ads_login_customer_id="0987654321",
            )
        )

    def test_neither_passes(self) -> None:
        validate_google_ads(Tenant())


class TestWhoSeesAndEditsThem:
    @pytest.mark.parametrize("field", FIELDS)
    def test_never_served_to_a_storefront(self, field: str) -> None:
        assert field not in TenantConfigSerializer().fields

    @pytest.mark.parametrize("field", FIELDS)
    def test_the_platform_operators_serializer_has_it(self, field: str) -> None:
        assert field in TenantAdminSerializer.Meta.fields

    @pytest.mark.parametrize("field", FIELDS)
    def test_it_is_not_among_the_stores_own_fields(self, field: str) -> None:
        assert field not in TENANT_SELF_EDITABLE_FIELDS

    def test_they_sit_in_the_marketing_tab_after_the_tag_labels(self) -> None:
        marketing = next(
            options["fields"]
            for title, options in TenantAdmin.fieldsets
            if str(title) == "Marketing"
        )
        after_labels = marketing.index("google_ads_page_view_label") + 1

        assert marketing[after_labels : after_labels + len(FIELDS)] == list(
            FIELDS
        )


SUBMITTED = {
    "google_ads_customer_id": "1111111111",
    "google_ads_login_customer_id": "2222222222",
    "google_ads_purchase_conversion_action_id": "333",
    "store_name": "Renamed store",
}


def _save_through_the_admin(request, tenant) -> None:
    form_class = admin_site.get_model_admin(Tenant).get_form(
        request, tenant, fields=list(SUBMITTED)
    )
    form = form_class(SUBMITTED, instance=tenant)
    assert form.is_valid(), form.errors
    form.save()
    tenant.refresh_from_db()


@pytest.mark.django_db
class TestWhoSavesThemInTheAdmin:
    @pytest.fixture
    def tenant(self):
        return store_tenant(
            "gads_ids_store",
            google_ads_customer_id="1234567890",
            google_ads_login_customer_id="0987654321",
            google_ads_purchase_conversion_action_id="987654321",
        )

    @pytest.mark.parametrize(
        "role", [TenantMembershipRole.OWNER, TenantMembershipRole.ADMIN]
    )
    def test_a_store_role_cannot_change_them(
        self, tenant, role, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(tenant)

        _save_through_the_admin(_request(_store_operator(tenant, role)), tenant)

        assert [getattr(tenant, field) for field in FIELDS] == [
            "1234567890",
            "0987654321",
            "987654321",
        ]
        # The submit itself saved: what is theirs to set changed.
        assert tenant.store_name == "Renamed store"

    def test_platform_staff_can(self, tenant, bind_tenant_and_schema):
        bind_tenant_and_schema(None)

        _save_through_the_admin(_request(_superuser()), tenant)

        assert [getattr(tenant, field) for field in FIELDS] == [
            "1111111111",
            "2222222222",
            "333",
        ]


def test_the_server_side_switch_is_off_by_default() -> None:
    row = next(
        entry
        for entry in EXTRA_SETTINGS_DEFAULTS
        if entry["name"] == "GOOGLE_ADS_SERVER_PURCHASES_ENABLED"
    )

    assert row["type"] == "bool"
    assert row["value"] is False
