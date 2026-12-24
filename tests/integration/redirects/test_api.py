"""``GET /api/v1/redirects``: the map the storefront keeps."""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from core.cache.registry import get_surface
from redirects import services
from redirects.factories import RedirectFactory
from tests.utils.staff import bind_store_tenant

pytestmark = pytest.mark.django_db


def get_map() -> dict:
    response = APIClient().get(reverse("redirects:redirect-map"))
    assert response.status_code == 200
    return response.json()


def reload(tenant) -> None:
    """The tenant as the next request reads it."""
    tenant.refresh_from_db()
    bind_store_tenant(tenant)


def test_the_map_holds_the_active_redirects_ready_for_a_header(tenant):
    RedirectFactory(from_path="/παλιό_page", to_path="/νέο?q=a%26b")
    RedirectFactory(from_path="/temp", to_path="/x", permanent=False)
    RedirectFactory(from_path="/off", to_path="/y", is_active=False)

    assert get_map() == {
        "/παλιό_page": {
            "to": "/%CE%BD%CE%AD%CE%BF?q=a%26b",
            "permanent": True,
        },
        "/temp": {"to": "/x", "permanent": False},
    }


def test_a_save_and_a_delete_are_read_at_once(tenant):
    row = RedirectFactory(from_path="/a", to_path="/b")
    reload(tenant)
    assert get_map() == {"/a": {"to": "/b", "permanent": True}}

    row.to_path = "/c"
    services.save_redirects([row])
    reload(tenant)
    assert get_map() == {"/a": {"to": "/c", "permanent": True}}

    row.delete()
    reload(tenant)
    assert get_map() == {}


def test_a_save_purges_the_storefronts_copy():
    surface = get_surface("redirects")

    assert surface.invalidated_by == ("redirects.Redirect",)
    assert surface.nuxt_patterns == ("cache:nitro:functions:redirectMap*",)
