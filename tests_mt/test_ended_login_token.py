"""A token works only while its login exists, in its own store.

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
from django.conf import settings
from django.contrib.admin import AdminSite
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory
from django.urls import reverse
from django_tenants.test.client import TenantClient
from django_tenants.utils import get_public_schema_name, schema_context

from admin.system import EndsTheSession
from core.session_store import SessionStore
from settings.security import SESSION_ENGINE
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import StaffTokenScope
from tenant.models import PlatformStaffToken, TenantDomain
from tests.utils.login import stored_session
from user.models import UserAccount
from user.services import logins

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


def test_a_token_is_of_its_own_stores_login(stores):
    """The same customer id in both: each looks among its own sessions."""
    store, other_store = stores
    _, token = _sign_in(store)
    _, theirs = _sign_in(other_store)
    assert _token_status(other_store, token) == 401

    with schema_context(other_store.schema_name):
        Session.objects.all().delete()

    assert _token_status(other_store, theirs) == 401
    assert _token_status(store, token) == 200


def test_a_staff_sign_out_ends_nothing_of_the_customer_with_the_same_id(
    stores,
):
    store, _ = stores
    _, token = _sign_in(store)
    with schema_context(get_public_schema_name()):
        staff = UserAccount.objects.create_user(
            id=SHARED_ID,
            email="mt-ended-login-staff@example.com",
            password=PASSWORD,
            is_staff=True,
            is_superuser=True,
        )
    client = TenantClient(store)
    with schema_context(store.schema_name):
        client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)
        client.post(reverse("admin:logout"))

    assert _token_status(store, token) == 200


def test_an_editor_belongs_to_the_admin_sign_in_of_its_store(
    mt_tenant, mt_tenant_b
):
    """Its token is in ``public``, the session it names in the store."""
    with schema_context(get_public_schema_name()):
        staff = UserAccount.objects.create_user(
            email="mt-editor@example.com",
            password=PASSWORD,
            is_staff=True,
            is_superuser=True,
        )
    with schema_context(mt_tenant.schema_name):
        session_key = stored_session(
            staff, PLATFORM_STAFF_BACKEND_PATH
        ).session_key
    with schema_context(get_public_schema_name()):
        _, token = PlatformStaffToken.objects.create(
            staff, scope=StaffTokenScope.BUILDER, session_key=session_key
        )

    def editor_status(store) -> int:
        return (
            TenantClient(store)
            .get(
                reverse("builder:staff-session"),
                HTTP_AUTHORIZATION=f"StaffBearer {token}",
            )
            .status_code
        )

    assert editor_status(mt_tenant) == 200
    assert editor_status(mt_tenant_b) == 401

    with schema_context(mt_tenant.schema_name):
        Session.objects.filter(session_key=session_key).delete()
    assert editor_status(mt_tenant) == 401


def test_a_replaced_secret_key_signs_no_staff_out_of_a_stores_admin(
    mt_tenant, settings
):
    """The session's row is in the store, the person's in ``public``."""
    with schema_context(get_public_schema_name()):
        staff = UserAccount.objects.create_user(
            email="mt-secret@example.com",
            password=PASSWORD,
            is_staff=True,
            is_superuser=True,
        )
    client = TenantClient(mt_tenant)
    with schema_context(mt_tenant.schema_name):
        client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)
        former = client.session.session_key
    with schema_context(get_public_schema_name()):
        _, token = PlatformStaffToken.objects.create(
            staff, scope=StaffTokenScope.BUILDER, session_key=former
        )
        [listed] = UserSession.objects.filter(session_key=former) or [
            UserSession.objects.create(
                user=staff, session_key=former, ip="203.0.113.7", user_agent=""
            )
        ]
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "a-new-secret-key-for-this-test-alone"

    pages = [client.get(reverse("admin:two_step_verification")).status_code]
    # What that request saved is enough without the former key.
    settings.SECRET_KEY_FALLBACKS = []
    cache.clear()
    pages.append(client.get(reverse("admin:two_step_verification")).status_code)

    assert pages == [200, 200]
    assert client.cookies[settings.SESSION_COOKIE_NAME].value == former
    with schema_context(get_public_schema_name()):
        assert not Session.objects.filter(session_key=former).exists()
        assert list(UserSession.objects.values_list("pk", "session_key")) == [
            (listed.pk, former)
        ]
    editor = TenantClient(mt_tenant).get(
        reverse("builder:staff-session"),
        HTTP_AUTHORIZATION=f"StaffBearer {token}",
    )
    assert editor.status_code == 200


def test_a_staff_session_deleted_on_the_platform_ends_in_its_store(
    mt_tenant, mt_public_tenant
):
    """Its row is in ``public``, the session where the person signed in."""
    with schema_context(get_public_schema_name()):
        TenantDomain.objects.get_or_create(
            domain="platform-mt.test",
            defaults={"tenant": mt_public_tenant, "is_primary": True},
        )
        operator, colleague = (
            UserAccount.objects.create_user(
                email=f"mt-{name}@example.com",
                password=PASSWORD,
                is_staff=True,
                is_superuser=True,
            )
            for name in ("operator", "colleague")
        )
        platform = TenantClient(mt_public_tenant)
        platform.force_login(operator, backend=PLATFORM_STAFF_BACKEND_PATH)
    store_admin = TenantClient(mt_tenant)
    with schema_context(mt_tenant.schema_name):
        store_admin.force_login(colleague, backend=PLATFORM_STAFF_BACKEND_PATH)
    page = reverse("admin:two_step_verification")
    assert store_admin.get(page).status_code == 200
    with schema_context(get_public_schema_name()):
        [row] = UserSession.objects.filter(user=colleague)

    deleted = platform.post(
        reverse(
            "platform_admin:usersessions_usersession_delete",
            args=[row.pk],
            urlconf=settings.PUBLIC_SCHEMA_URLCONF,
        ),
        {"post": "yes"},
    )

    assert deleted.status_code == 302
    assert store_admin.get(page).status_code == 302
    with schema_context(mt_tenant.schema_name):
        assert not Session.objects.filter(session_key=row.session_key).exists()


def test_a_staff_session_that_gets_a_new_key_as_it_is_deleted_ends_too(
    mt_tenant,
):
    """Right after the deletion on the platform has read its rows."""
    with schema_context(get_public_schema_name()):
        colleague = UserAccount.objects.create_user(
            email="mt-colleague@example.com",
            password=PASSWORD,
            is_staff=True,
            is_superuser=True,
        )
    with schema_context(mt_tenant.schema_name):
        former = stored_session(
            colleague, PLATFORM_STAFF_BACKEND_PATH
        ).session_key
    assert former is not None
    looks: list[str] = []

    def then_the_key_changes(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if f'FROM "{UserSession._meta.db_table}"' in sql and not looks:
            looks.append(sql)
            with schema_context(mt_tenant.schema_name):
                SessionStore(former).cycle_key()
        return result

    with schema_context(get_public_schema_name()):
        UserSession.objects.create(
            user=colleague, session_key=former, ip="203.0.113.7", user_agent=""
        )
        page = EndsTheSession(UserSession, AdminSite())
        with connection.execute_wrapper(then_the_key_changes):
            page.delete_queryset(
                RequestFactory().post("/"),
                UserSession.objects.filter(user=colleague),
            )
        assert not UserSession.objects.exists()

    assert len(looks) == 1
    with schema_context(mt_tenant.schema_name):
        assert not Session.objects.exists()


def test_a_staff_sign_out_on_the_platform_needs_no_customer_tables(
    mt_public_tenant,
):
    """``public`` has the links' table, always empty, and no customer
    tokens."""
    with schema_context(get_public_schema_name()):
        logins.clear_up(["a-staff-session"])
