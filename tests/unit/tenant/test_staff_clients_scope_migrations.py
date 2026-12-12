"""The migrations that give the AI apps already connected for staff the
scopes added since they registered (``tenant.0081`` the page builder's,
``tenant.0085`` every area of the AI app's writes), leaving every other
client alone."""

from __future__ import annotations

from importlib import import_module

import pytest
from allauth.idp.oidc.models import Client
from django.apps import apps

from agent.staff import STAFF_CLIENT_SCOPES

pytestmark = pytest.mark.django_db

builder_scopes = import_module(
    "tenant.migrations.0081_staff_clients_builder_scope"
)
action_scopes = import_module(
    "tenant.migrations.0085_staff_clients_action_scopes"
)


def client_with(*scopes: str) -> Client:
    client = Client(name="App")
    client.set_scopes(list(scopes))
    client.save()
    return client


@pytest.mark.parametrize(
    "migration", [builder_scopes, action_scopes], ids=["0081", "0085"]
)
def test_a_staff_client_gets_the_whole_staff_list(migration):
    staff = client_with("admin:orders:read", "offline_access")
    shopper = client_with("openid", "orders:read")

    migration.widen_staff_clients(apps, None)

    staff.refresh_from_db()
    shopper.refresh_from_db()
    assert staff.get_scopes() == list(migration.STAFF_CLIENT_SCOPES)
    assert shopper.get_scopes() == ["openid", "orders:read"]


def test_the_newest_frozen_list_is_this_releases_staff_list():
    """A scope added to ``agent.staff`` needs a migration like these: a
    connected client would otherwise be refused it (``invalid_scope``)."""
    assert list(action_scopes.STAFF_CLIENT_SCOPES) == list(STAFF_CLIENT_SCOPES)


def test_each_list_only_adds_to_the_one_before():
    assert set(builder_scopes.STAFF_CLIENT_SCOPES) < set(
        action_scopes.STAFF_CLIENT_SCOPES
    )
