"""A feature gate's 404 is logged, so it can be told from a missing object.

The response stays a bare 404 (the route must look unregistered). The log
line is what the ``GrooveShopFeatureGateRefused`` alert counts: a client
still calling a route its store has switched off.
"""

from __future__ import annotations

import logging
import re
from unittest.mock import patch

import pytest
from django.db import DEFAULT_DB_ALIAS, connections
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from tenant.permissions import REFUSED_MESSAGE
from tests.utils.staff import store_tenant

pytestmark = pytest.mark.django_db


def _refusals(caplog):
    return [
        record
        for record in caplog.records
        if record.name == "tenant.permissions"
        and record.getMessage() == REFUSED_MESSAGE
    ]


def test_a_plan_gate_refusal_is_logged(caplog, monkeypatch):
    tenant = store_tenant("gate_log_blog_off", blog_enabled=False)
    monkeypatch.setattr(
        connections[DEFAULT_DB_ALIAS], "tenant", tenant, raising=False
    )

    with caplog.at_level(logging.INFO, logger="tenant.permissions"):
        response = APIClient().get(reverse("blog-post-list"))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    (record,) = _refusals(caplog)
    fields = dict(record.fields)
    assert re.fullmatch(r"[0-9a-f]{16}", fields.pop("client_hash"))
    assert fields == {
        "gate": "IsBlogEnabled",
        "switch": "blog_enabled",
        "route": "api/v1/blog/post",
        "method": "GET",
        "caller": "unverified",
        "edge": False,
    }


@pytest.fixture
def refused_line(caplog, monkeypatch, settings):
    """The fields of the line a blog-off store logs for one request."""
    settings.AGENT_GATEWAY_INTERNAL_SECRET = "gateway-secret"
    settings.NUXT_CACHE_PURGE_TOKEN = "storefront-token"
    settings.ORIGIN_VERIFY_SECRET = "edge-secret"
    tenant = store_tenant("gate_log_caller", blog_enabled=False)
    monkeypatch.setattr(
        connections[DEFAULT_DB_ALIAS], "tenant", tenant, raising=False
    )

    def request(**headers):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="tenant.permissions"):
            APIClient().get(reverse("blog-post-list"), headers=headers)
        (record,) = _refusals(caplog)
        return record.fields

    return request


@pytest.mark.parametrize(
    ("headers", "caller"),
    [
        ({"X-Internal-Gateway": "gateway-secret"}, "gateway"),
        ({"X-Internal-Token": "storefront-token"}, "storefront"),
        # Present but wrong, or one client's secret in the other's header,
        # proves nothing.
        ({"X-Internal-Gateway": "wrong"}, "unverified"),
        ({"X-Internal-Gateway": "\xff"}, "unverified"),
        ({"X-Internal-Gateway": "storefront-token"}, "unverified"),
        ({"X-Internal-Token": "gateway-secret"}, "unverified"),
        ({}, "unverified"),
    ],
)
def test_the_line_names_only_a_caller_it_can_verify(
    refused_line, headers, caller
):
    assert refused_line(**headers)["caller"] == caller


@pytest.mark.parametrize(
    ("proof", "edge"), [("edge-secret", True), ("wrong", False)]
)
def test_the_line_says_whether_the_request_came_through_the_edge(
    refused_line, proof, edge
):
    assert refused_line(**{"X-Origin-Verify": proof})["edge"] is edge


def test_the_client_is_counted_by_a_hash_and_never_written(refused_line):
    def visitor(address):
        return refused_line(
            **{"X-Origin-Verify": "edge-secret", "CF-Connecting-IP": address}
        )

    first = visitor("203.0.113.7")

    assert visitor("203.0.113.7")["client_hash"] == first["client_hash"]
    assert visitor("203.0.113.8")["client_hash"] != first["client_hash"]
    # One IPv6 subscriber is one client, as in the rate limits.
    assert (
        visitor("2001:db8:1:1::1")["client_hash"]
        == visitor("2001:db8:1:1::2")["client_hash"]
    )
    assert "203.0.113" not in str(first)


def test_the_hash_is_keyed(refused_line, settings):
    """Without the key, the hash of an address cannot be looked up."""
    first = refused_line()["client_hash"]
    settings.SECRET_KEY = "another-key"

    assert refused_line()["client_hash"] != first


def test_an_unproven_address_is_not_the_client(refused_line):
    """A caller at a node IP names any ``CF-Connecting-IP`` it likes: without
    the edge proof it stays the one peer."""
    hashes = {
        refused_line(**{"CF-Connecting-IP": address})["client_hash"]
        for address in ("203.0.113.7", "203.0.113.8")
    }

    assert len(hashes) == 1


def test_a_store_setting_refusal_is_logged(caplog):
    with (
        patch(
            "extra_settings.models.Setting.get",
            side_effect=lambda key, default=None: (
                False if key == "PRODUCT_REVIEWS_ENABLED" else default
            ),
        ),
        caplog.at_level(logging.INFO, logger="tenant.permissions"),
    ):
        response = APIClient().get(reverse("product-review-list"))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    (record,) = _refusals(caplog)
    assert record.fields["gate"] == "IsProductReviewsEnabled"
    assert record.fields["switch"] == "PRODUCT_REVIEWS_ENABLED"


def test_an_open_gate_logs_nothing(caplog, monkeypatch):
    tenant = store_tenant("gate_log_blog_on", blog_enabled=True)
    monkeypatch.setattr(
        connections[DEFAULT_DB_ALIAS], "tenant", tenant, raising=False
    )

    with caplog.at_level(logging.INFO, logger="tenant.permissions"):
        response = APIClient().get(reverse("blog-post-list"))

    assert response.status_code == status.HTTP_200_OK
    assert _refusals(caplog) == []
