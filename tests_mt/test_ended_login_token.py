"""An ended login ends its API token in its own store alone.

Both stores have a customer with the same id, as they do in production: ids
are given out per schema. A staff member of the platform may share it too. The
main suite has one user table and cannot hold them.
"""

from __future__ import annotations

import json
import secrets

import pytest
from allauth.account.models import EmailAddress
from allauth.usersessions.models import UserSession
from django.db import connection
from django.urls import reverse
from django_tenants.test.client import TenantClient
from django_tenants.utils import get_public_schema_name, schema_context
from knox.models import get_token_model

from settings.security import SESSION_ENGINE
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from user.models import UserAccount

pytestmark = pytest.mark.django_db

SHARED_ID = 901_100
EMAIL = "mt-ended-login@example.com"
PASSWORD = secrets.token_urlsafe(16)
BASE = "/_allauth/app/v1"


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    settings.SESSION_ENGINE = SESSION_ENGINE
    yield
    # A request through ``TenantClient`` leaves the connection on the
    # store's schema.
    connection.set_schema_to_public()


@pytest.fixture
def stores(mt_tenant, mt_tenant_b):
    for store in (mt_tenant, mt_tenant_b):
        with schema_context(store.schema_name):
            customer = UserAccount.objects.create_user(
                id=SHARED_ID, email=EMAIL, password=PASSWORD
            )
            EmailAddress.objects.create(
                user=customer, email=EMAIL, verified=True, primary=True
            )
    return mt_tenant, mt_tenant_b


def _sign_in(store) -> tuple[str, str]:
    response = TenantClient(store).post(
        f"{BASE}/auth/login",
        json.dumps({"email": EMAIL, "password": PASSWORD}),
        content_type="application/json",
    )
    assert response.status_code == 200
    meta = response.json()["meta"]
    return meta["session_token"], meta["access_token"]


def _token_status(store, token: str) -> int:
    return (
        TenantClient(store)
        .get(
            reverse("user-account-detail", kwargs={"pk": SHARED_ID}),
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        .status_code
    )


@pytest.mark.parametrize("way", ["ended", "signed out"])
def test_the_other_stores_customer_keeps_every_login(stores, way):
    store, other_store = stores
    (own, own_token), (ended, ended_token) = _sign_in(store), _sign_in(store)
    _, theirs = _sign_in(other_store)
    caller = TenantClient(store, headers={"x-session-token": own})

    if way == "ended":
        with schema_context(store.schema_name):
            pk = UserSession.objects.get(session_key=ended).pk
        caller.delete(
            f"{BASE}/auth/sessions",
            json.dumps({"sessions": [pk]}),
            content_type="application/json",
        )
        gone, kept = ended_token, own_token
    else:
        caller.delete(f"{BASE}/auth/session")
        gone, kept = own_token, ended_token

    assert _token_status(store, gone) == 401
    assert _token_status(store, kept) == 200
    assert _token_status(other_store, theirs) == 200


def test_a_staff_sign_out_ends_nothing_of_the_customer_with_the_same_id(
    stores,
):
    store, _ = stores
    _sign_in(store)
    with schema_context(get_public_schema_name()):
        staff = UserAccount.objects.create_user(
            id=SHARED_ID,
            email="mt-ended-login-staff@example.com",
            password=PASSWORD,
            is_staff=True,
            is_superuser=True,
        )
    with schema_context(store.schema_name):
        customer = UserAccount.objects.get(pk=SHARED_ID)
        # Named by no session, as one from before the note was kept.
        get_token_model().objects.create(user=customer)
        client = TenantClient(store)
        client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)

        client.post(reverse("admin:logout"))

    with schema_context(store.schema_name):
        assert get_token_model().objects.filter(user_id=SHARED_ID).count() == 2
