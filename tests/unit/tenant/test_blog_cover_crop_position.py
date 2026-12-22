"""``BLOG_COVER_CROP_POSITION`` store setting and ``TenantConfig.blogCoverCropPosition``.

The storefront crops blog cover images with the media service's crop position.
Stores default to ``attention`` and can pick ``center`` or ``entropy``; invalid
values are refused when the setting is validated, and the platform (public
schema) always answers the declared default.
"""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.test.client import Client
from extra_settings.models import Setting

from tenant.models import Tenant, TenantDomain
from tenant.serializers import TenantConfigSerializer
from tenant.validators import (
    BLOG_COVER_CROP_POSITIONS,
    validate_blog_cover_crop_position_setting,
)
from tests.utils.staff import store_tenant


def _set_crop_position(value: str) -> Setting:
    setting, _ = Setting.objects.get_or_create(
        name="BLOG_COVER_CROP_POSITION",
        defaults={"value_type": Setting.TYPE_STRING},
    )
    setting.value_string = value
    setting.save()
    return setting


@pytest.mark.parametrize("position", BLOG_COVER_CROP_POSITIONS)
def test_validator_accepts_each_allowed_crop_position(position):
    assert validate_blog_cover_crop_position_setting(position) is True


@pytest.mark.parametrize(
    "value",
    ["", None, "centre", "top", "Attention", "CENTER", 0, False],
)
def test_validator_refuses_invalid_crop_positions(value):
    assert validate_blog_cover_crop_position_setting(value) is False


@pytest.mark.django_db
def test_setting_full_clean_refuses_invalid_value_and_accepts_center():
    Setting.set_defaults_from_settings()
    setting = Setting.objects.get(name="BLOG_COVER_CROP_POSITION")

    setting.value_string = "centre"
    with pytest.raises(ValidationError):
        setting.full_clean()

    setting.value_string = "center"
    setting.full_clean()


@pytest.mark.django_db
def test_tenant_config_defaults_to_attention_when_row_is_missing():
    Setting.objects.filter(name="BLOG_COVER_CROP_POSITION").delete()

    data = TenantConfigSerializer(store_tenant("blog_crop_default")).data

    assert data["blog_cover_crop_position"] == "attention"


@pytest.mark.django_db
@pytest.mark.parametrize("position", ["center", "entropy", "attention"])
def test_tenant_config_serves_stored_crop_position(position):
    _set_crop_position(position)

    data = TenantConfigSerializer(store_tenant("blog_crop_stored")).data

    assert data["blog_cover_crop_position"] == position


@pytest.mark.django_db
def test_platform_public_schema_answers_the_default():
    _set_crop_position("center")
    public, _ = Tenant.objects.get_or_create(
        schema_name="public",
        defaults={
            "name": "Platform",
            "slug": "public",
            "owner_email": "platform@example.com",
        },
    )

    data = TenantConfigSerializer(public).data

    assert data["blog_cover_crop_position"] == "attention"


@pytest.mark.django_db
def test_resolve_endpoint_serves_camel_case_blog_cover_crop_position():
    tenant = store_tenant("blog_crop_resolve")
    TenantDomain.objects.create(
        tenant=tenant,
        domain="blog-crop-resolve.example",
        is_primary=True,
    )
    _set_crop_position("center")

    response = Client().get(
        "/api/v1/tenant/resolve?domain=blog-crop-resolve.example"
    )

    assert response.status_code == 200
    assert response.json()["blogCoverCropPosition"] == "center"


@pytest.mark.django_db
def test_saving_blog_cover_crop_position_bumps_cache_generation(
    bind_tenant_and_schema,
):
    tenant = store_tenant("blog_crop_cache")
    before = tenant.cache_generation
    bind_tenant_and_schema(tenant)

    _set_crop_position("entropy")

    tenant.refresh_from_db()
    assert tenant.cache_generation == before + 1


def test_blog_cover_crop_position_is_always_served_in_the_schema():
    field = TenantConfigSerializer().fields["blog_cover_crop_position"]
    # drf-spectacular lists every read-only property as required.
    assert field.read_only is True
    assert tuple(field.choices) == BLOG_COVER_CROP_POSITIONS
