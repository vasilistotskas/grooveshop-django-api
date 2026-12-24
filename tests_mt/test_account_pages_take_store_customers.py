"""A store's account pages accept only the store's own customers.

A platform staff session is signed out there, whatever its role, and the store
admin stays signed in. The main suite has one user table and no hosts.
"""

from __future__ import annotations

import secrets
from io import BytesIO

import pytest
from allauth.account.models import EmailAddress
from allauth.idp.oidc.models import Client as OAuthClient
from allauth.idp.oidc.models import Token
from asgiref.sync import async_to_sync
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client as HostClient
from django.urls import resolve, reverse
from django_tenants.test.client import TenantClient
from django_tenants.utils import get_public_schema_name, schema_context
from PIL import Image

from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tenant.middleware import STAFF_CONNECT_URLCONF
from tenant.models import UserTenantMembership
from urls import CUSTOMER_IDENTITY_VIEWS
from user.models import UserAccount

pytestmark = pytest.mark.django_db

ACCOUNT_ID = 900_900
CONNECT_HOST = "connect-accounts-mt.test"
CUSTOMER_EMAIL = "mt-account-shopper@example.com"
REDIRECT_URI = "https://rp.example.com/callback"
PASSWORD = secrets.token_urlsafe(16)
NEW_PASSWORD = secrets.token_urlsafe(16)

SESSION_URL = "/_allauth/app/v1/auth/session"
LOGIN_URL = "/_allauth/app/v1/auth/login"
EMAILS_URL = "/_allauth/app/v1/account/email"
CHANGE_URL = "/_allauth/app/v1/account/password/change"


@pytest.fixture(autouse=True)
def _back_to_public():
    yield
    # A request through ``TenantClient`` leaves the connection on the
    # store's schema.
    connection.set_schema_to_public()


def _staff(store, *, role=TenantMembershipRole.OWNER, active=True, **flags):
    with schema_context(get_public_schema_name()):
        staff = UserAccount.objects.create_user(
            id=ACCOUNT_ID,
            email="mt-account-staff@example.com",
            password=PASSWORD,
            is_staff=True,
            **flags,
        )
        if store is not None:
            UserTenantMembership.objects.create(
                user=staff,
                tenant=store,
                role=role,
                is_active=active,
            )
    return staff


@pytest.fixture(params=["team", "other_store", "former", "superuser"])
def identity(request, mt_tenant, mt_tenant_b):
    """A platform staff account, and whether this store's admin opens for it."""
    kind = request.param
    if kind == "superuser":
        return _staff(None, is_superuser=True), True
    store = mt_tenant_b if kind == "other_store" else mt_tenant
    return _staff(store, active=kind != "former"), kind == "team"


@pytest.fixture
def customer(mt_tenant):
    with schema_context(mt_tenant.schema_name):
        user = UserAccount.objects.create_user(
            id=ACCOUNT_ID, email=CUSTOMER_EMAIL, password=PASSWORD
        )
        EmailAddress.objects.create(
            user=user, email=CUSTOMER_EMAIL, verified=True, primary=True
        )
    return user


@pytest.fixture
def oauth_client(mt_tenant):
    with schema_context(mt_tenant.schema_name):
        client = OAuthClient(name="Account pages agent")
        client.set_scopes(["openid"])
        client.set_redirect_uris([REDIRECT_URI])
        client.set_response_types(["code"])
        client.set_grant_types(["authorization_code"])
        client.save()
    return client


def _authorize(client, oauth_client):
    return client.get(
        reverse("idp:oidc:authorization"),
        {
            "client_id": oauth_client.id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "openid",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256",
        },
    )


def _signed_in_to_the_admin(mt_tenant, staff):
    client = TenantClient(mt_tenant)
    # The store's sessions live in its schema.
    with schema_context(mt_tenant.schema_name):
        client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)
    return client


def _customer_row(mt_tenant):
    with schema_context(mt_tenant.schema_name):
        return UserAccount.objects.filter(email=CUSTOMER_EMAIL).values().get()


def test_a_staff_session_is_signed_out_on_the_account_pages(
    mt_tenant, identity, customer, oauth_client
):
    staff, opens_admin = identity
    client = _signed_in_to_the_admin(mt_tenant, staff)
    before = _customer_row(mt_tenant)
    login_url = reverse("account_login")

    for response in (
        client.get(reverse("account_email")),
        client.post(
            reverse("account_change_password"),
            {
                "oldpassword": PASSWORD,
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
            },
        ),
        _authorize(client, oauth_client),
    ):
        assert response.status_code == 302
        assert response["Location"].startswith(f"{login_url}?next=")

    assert async_to_sync(response.wsgi_request.auser)().is_anonymous
    assert _customer_row(mt_tenant) == before
    with schema_context(mt_tenant.schema_name):
        assert not Token.objects.exists()
    admin = client.get(reverse("admin:index"))
    assert admin.status_code == (200 if opens_admin else 302)


def test_a_staff_session_key_is_no_session_of_the_headless_api(
    mt_tenant, identity, customer
):
    staff, _ = identity
    signed_in = _signed_in_to_the_admin(mt_tenant, staff)
    headers = {"X-Session-Token": signed_in.session.session_key}
    client = TenantClient(mt_tenant)
    before = _customer_row(mt_tenant)

    session = client.get(SESSION_URL, headers=headers)
    emails = client.get(EMAILS_URL, headers=headers)
    change = client.post(
        CHANGE_URL,
        {"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        content_type="application/json",
        headers=headers,
    )

    assert [r.status_code for r in (session, emails, change)] == [410] * 3
    assert _customer_row(mt_tenant) == before


def test_a_customer_signing_in_over_the_admin_replaces_its_session(
    mt_tenant, customer, oauth_client
):
    client = _signed_in_to_the_admin(mt_tenant, _staff(mt_tenant))

    login = client.post(
        reverse("account_login"),
        {"login": CUSTOMER_EMAIL, "password": PASSWORD},
    )

    assert login.status_code == 302
    with schema_context(mt_tenant.schema_name):
        session = client.session
        assert session[SESSION_KEY] == str(customer.pk)
        assert session[BACKEND_SESSION_KEY] != PLATFORM_STAFF_BACKEND_PATH
    emails = client.get(reverse("account_email"))
    assert emails.status_code == 200
    assert CUSTOMER_EMAIL in emails.content.decode()
    assert _authorize(client, oauth_client).status_code == 200
    assert client.get(reverse("mfa_index")).status_code == 200
    changed = client.post(
        reverse("account_change_password"),
        {
            "oldpassword": PASSWORD,
            "password1": NEW_PASSWORD,
            "password2": NEW_PASSWORD,
        },
    )
    assert changed.status_code == 302
    with schema_context(mt_tenant.schema_name):
        customer.refresh_from_db()
        assert customer.check_password(NEW_PASSWORD)
    assert client.get(reverse("admin:index")).status_code == 302

    app = TenantClient(mt_tenant)
    signed_in = app.post(
        LOGIN_URL,
        {"email": CUSTOMER_EMAIL, "password": NEW_PASSWORD},
        content_type="application/json",
    )
    assert signed_in.status_code == 200
    token = signed_in.json()["meta"]["session_token"]
    listed = app.get(EMAILS_URL, headers={"X-Session-Token": token})
    assert listed.status_code == 200
    assert [row["email"] for row in listed.json()["data"]] == [CUSTOMER_EMAIL]


def test_the_staff_connect_host_keeps_its_staff_session(
    settings, mt_public_tenant
):
    settings.STAFF_CONNECT_HOST = CONNECT_HOST
    settings.ALLOWED_HOSTS = [*settings.ALLOWED_HOSTS, CONNECT_HOST]
    # The provider's own views are the same ones on a store's host.
    view = resolve("/identity/o/logout", STAFF_CONNECT_URLCONF).func
    assert view in CUSTOMER_IDENTITY_VIEWS
    staff = _staff(None, is_superuser=True)
    client = HostClient(headers={"host": CONNECT_HOST})
    with schema_context(get_public_schema_name()):
        client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)

    # Asked whether to sign out, which only a signed-in visitor is.
    assert client.get("/identity/o/logout").status_code == 200


@pytest.mark.parametrize(
    ("member", "expected"),
    [
        (TenantMembershipRole.OWNER, (405, 200)),
        (TenantMembershipRole.ADMIN, (405, 200)),
        ("superuser", (405, 200)),
        (TenantMembershipRole.STAFF, (403, 403)),
        ("former", (403, 403)),
        ("other_store", (403, 403)),
    ],
)
def test_the_editor_upload_is_for_the_stores_admins(
    mt_tenant, mt_tenant_b, settings, tmp_path, member, expected
):
    settings.MEDIA_ROOT = str(tmp_path)
    role = (
        member
        if isinstance(member, TenantMembershipRole)
        else TenantMembershipRole.OWNER
    )
    if member == "superuser":
        staff = _staff(None, is_superuser=True)
    else:
        store = mt_tenant_b if member == "other_store" else mt_tenant
        staff = _staff(store, role=role, active=member != "former")
    client = _signed_in_to_the_admin(mt_tenant, staff)
    url = reverse("upload_image")
    picture = BytesIO()
    Image.new("RGB", (4, 4)).save(picture, "PNG")

    opened = client.get(url)
    sent = client.post(
        url,
        {"file": SimpleUploadedFile("editor.png", picture.getvalue())},
    )

    assert (opened.status_code, sent.status_code) == expected


@pytest.mark.parametrize("flags", [{}, {"is_superuser": True}])
def test_a_customer_session_uploads_no_editor_image(mt_tenant, flags):
    _staff(mt_tenant)
    with schema_context(mt_tenant.schema_name):
        shopper = UserAccount.objects.create_user(
            id=ACCOUNT_ID,
            email=CUSTOMER_EMAIL,
            password=PASSWORD,
            **flags,
        )
    client = TenantClient(mt_tenant)
    with schema_context(mt_tenant.schema_name):
        client.force_login(shopper)

    response = client.get(reverse("upload_image"))

    assert response.status_code == 403
    assert response.json()["code"] == "upload_forbidden"


@pytest.mark.parametrize("write", ["save", "delete"])
def test_a_platform_account_is_written_in_the_public_schema_only(
    mt_tenant, customer, write
):
    staff = _staff(mt_tenant)
    staff._is_platform_identity = True
    before = _customer_row(mt_tenant)

    with (
        schema_context(mt_tenant.schema_name),
        pytest.raises(RuntimeError),
    ):
        getattr(staff, write)()

    assert _customer_row(mt_tenant) == before
    with schema_context(get_public_schema_name()):
        staff.save()
