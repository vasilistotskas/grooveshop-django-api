"""``tenant.0081`` gives the AI apps already connected for staff the
page builder scope, and leaves every other client alone."""

from __future__ import annotations

from importlib import import_module

import pytest
from allauth.idp.oidc.models import Client
from django.apps import apps

from agent.staff import STAFF_CLIENT_SCOPES

pytestmark = pytest.mark.django_db

migration = import_module("tenant.migrations.0081_staff_clients_builder_scope")


def client_with(*scopes: str) -> Client:
    client = Client(name="App")
    client.set_scopes(list(scopes))
    client.save()
    return client


def test_a_staff_client_gets_the_whole_staff_list():
    staff = client_with("admin:orders:read", "offline_access")
    shopper = client_with("openid", "orders:read")

    migration.widen_staff_clients(apps, None)

    staff.refresh_from_db()
    shopper.refresh_from_db()
    assert staff.get_scopes() == list(STAFF_CLIENT_SCOPES)
    assert shopper.get_scopes() == ["openid", "orders:read"]


def test_the_frozen_list_is_this_releases_staff_list():
    assert list(migration.STAFF_CLIENT_SCOPES) == list(STAFF_CLIENT_SCOPES)
