from __future__ import annotations

from dataclasses import replace
from unittest import mock

import pytest
from django.db import connection
from rest_framework.test import APIClient

from builder import storefront
from builder.storefront import clear_catalogue_cache
from core import uploads
from tenant import features
from tenant.enum import TenantMembershipRole
from tests.utils.builder import FakeCatalogue, default_blocks
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)


def _pinned_with_fakes():
    """The pinned catalogue as a release of Django has it: with every block
    the storefront that serves has, the faked ones here."""
    pinned = storefront.pinned_catalogue(connection.schema_name)
    fakes = {block["type"]: mock.sentinel.block for block in default_blocks()}
    return replace(pinned, _index={**pinned._index, **fakes})


@pytest.fixture
def catalogue(settings):
    """The storefront's catalogue endpoint, faked where ``requests`` leaves."""
    settings.NUXT_INTERNAL_BASE_URL = "http://storefront.test"
    fake = FakeCatalogue()
    clear_catalogue_cache()
    with (
        mock.patch("builder.storefront.requests.get", side_effect=fake.get),
        mock.patch("builder.services.review._pinned", _pinned_with_fakes),
    ):
        yield fake
    clear_catalogue_cache()


@pytest.fixture
def tenant():
    tenant = store_tenant("builder_store", available_locales=["el", "en"])
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture
def features_on():
    """Every feature a block names is on, unless a test says otherwise."""
    with mock.patch.object(features, "feature_on", return_value=True) as fake:
        yield fake


@pytest.fixture
def admin(tenant):
    return store_staff(tenant, role=TenantMembershipRole.ADMIN)


@pytest.fixture
def staff(tenant):
    return store_staff(tenant, role=TenantMembershipRole.STAFF)


def api_as(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.fixture
def limits(monkeypatch):
    """Replace the media service's image limits for one test: call it with
    the byte caps (a contract format name to bytes) and/or the pixel limit."""
    real = uploads.image_limits()

    def use(*, max_file_bytes=None, source_pixel_limit=None):
        uploads.image_limits.cache_clear()
        monkeypatch.setattr(
            uploads,
            "image_limits",
            lambda: uploads.ImageLimits(
                max_file_bytes=max_file_bytes or real.max_file_bytes,
                source_pixel_limit=source_pixel_limit
                or real.source_pixel_limit,
            ),
        )
        monkeypatch.setattr(
            "builder.media_services.image_limits", uploads.image_limits
        )

    return use
