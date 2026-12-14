"""The store's Google Ads ids for the server-side purchase
(``google_ads_dm``): where the Data Manager API ingests the order.

They are not secrets (they are in the Google Ads UI), so they are plain
fields, validated where they are saved, editable by the store's own
operators and never part of the storefront's config.
"""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError

from settings.store_settings import EXTRA_SETTINGS_DEFAULTS
from tenant.admin.tenant import TenantAdmin
from tenant.models import Tenant
from tenant.models.tenant_rules import validate_google_ads
from tenant.role_scopes import TENANT_SELF_EDITABLE_FIELDS
from tenant.serializers import TenantAdminSerializer, TenantConfigSerializer
from tenant.validators import (
    validate_google_ads_conversion_action_id,
    validate_google_ads_customer_id,
)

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
        with pytest.raises(ValidationError) as caught:
            Tenant._meta.get_field(field).run_validators(value)

        assert caught.value.messages

    @pytest.mark.parametrize("field", FIELDS)
    def test_empty_is_allowed_and_the_database_defaults_it(
        self, field: str
    ) -> None:
        model_field = Tenant._meta.get_field(field)

        assert model_field.blank is True
        assert model_field.db_default == ""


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
    def test_the_stores_own_operators_may_edit_it(self, field: str) -> None:
        assert field in TENANT_SELF_EDITABLE_FIELDS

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


def test_the_server_side_switch_is_off_by_default() -> None:
    row = next(
        entry
        for entry in EXTRA_SETTINGS_DEFAULTS
        if entry["name"] == "GOOGLE_ADS_SERVER_PURCHASES_ENABLED"
    )

    assert row["type"] == "bool"
    assert row["value"] is False
