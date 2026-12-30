"""E2E-style tests for the platform-staff-only admin login flow.

Exercises the real HTTP login view (``django.test.Client``) end to
end — POST credentials, follow the resulting session, then GET
``/admin/``. See ``tests/unit/admin/test_admin_site_permissions.py``
for narrower ``has_permission()``-level unit tests.

NOTE on "host" semantics: ``tests/conftest.py`` strips
``django_tenants.middleware.main.TenantMainMiddleware`` and sets
``DATABASE_ROUTERS = []`` for the WHOLE test session — no test in this
suite gets real hostname-based schema routing (see the ``bind_tenant_and_schema``
fixture docstring in ``tests/conftest.py``). These tests simulate
"being on tenant X's host" the same way the rest of the suite does:
binding ``connection.tenant`` directly. ``SERVER_NAME`` is set on each
request for readability/documentation only — it has no bearing on
tenant resolution under this harness.
"""

from __future__ import annotations

import pytest
from django.contrib.sessions.backends.cache import SessionStore
from django.core.management import call_command
from django.test import Client, RequestFactory
from django.urls import reverse
from django_tenants.utils import get_public_schema_name
from unfold.widgets import BASE_INPUT_CLASSES

from admin.forms import PlatformAdminAuthenticationForm
from tenant.enum import TenantMembershipRole
from tenant.models import Tenant, UserTenantMembership
from tests.utils.staff import enrol_staff_mfa, store_tenant
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

LOGIN_URL = "/admin/login/"
INDEX_URL = "/admin/"


@pytest.fixture
def tenant_a(db):
    return store_tenant("loginflow_tenant_a")


@pytest.fixture
def tenant_b(db):
    return store_tenant("loginflow_tenant_b")


def _login(client, *, username, password, server_name, otp=""):
    # AdminSite.login() only pre-fills the "next" hidden field for GET
    # rendering; LOGIN_REDIRECT_URL points at the Nuxt storefront, so
    # the POST must carry "next" explicitly to land back on /admin/.
    response = client.post(
        LOGIN_URL,
        {
            "step": "password",
            "username": username,
            "password": password,
            "next": INDEX_URL,
        },
        SERVER_NAME=server_name,
    )
    if not otp:
        return response
    # The second factor is a post of its own.
    return client.post(
        LOGIN_URL,
        {"step": "code", "otp_code": otp, "next": INDEX_URL},
        SERVER_NAME=server_name,
    )


class TestAdminLoginFlow:
    def test_the_store_login_form_posts_next_to_the_admin(
        self, tenant_a, bind_tenant_and_schema
    ):
        """The form a browser submits carries next itself; without it a
        login falls back to LOGIN_REDIRECT_URL, the storefront."""
        bind_tenant_and_schema(tenant_a)

        response = Client().get(LOGIN_URL, SERVER_NAME="tenant-a.example.com")

        assert response.status_code == 200
        assert (
            f'<input type="hidden" name="next" value="{INDEX_URL}">'
            in response.content.decode()
        )

    def test_staff_with_membership_reaches_admin_index(
        self, tenant_a, bind_tenant_and_schema
    ):
        staff = UserAccountFactory(is_staff=True, plain_password="pw12345")
        codes = enrol_staff_mfa(staff)
        UserTenantMembership.objects.create(
            user=staff,
            tenant=tenant_a,
            role=TenantMembershipRole.STAFF,
            is_active=True,
        )
        bind_tenant_and_schema(tenant_a)

        client = Client()
        response = _login(
            client,
            username=staff.email,
            password="pw12345",
            server_name="tenant-a.example.com",
            otp=codes[0],
        )
        assert response.status_code == 302
        assert response.url == INDEX_URL

        index_response = client.get(
            INDEX_URL, SERVER_NAME="tenant-a.example.com"
        )
        assert index_response.status_code == 200

    def test_staff_without_membership_login_ok_but_admin_denied(
        self, tenant_a, tenant_b, bind_tenant_and_schema
    ):
        staff = UserAccountFactory(is_staff=True, plain_password="pw12345")
        codes = enrol_staff_mfa(staff)
        UserTenantMembership.objects.create(
            user=staff,
            tenant=tenant_a,
            role=TenantMembershipRole.STAFF,
            is_active=True,
        )

        client = Client()
        # PlatformStaffBackend only checks is_active/is_staff on the
        # PUBLIC row — not tenant membership — so authentication
        # succeeds regardless of which tenant is bound.
        bind_tenant_and_schema(tenant_b)
        response = _login(
            client,
            username=staff.email,
            password="pw12345",
            server_name="tenant-b.example.com",
            otp=codes[0],
        )
        assert response.status_code == 302
        assert response.url == INDEX_URL

        index_response = client.get(
            INDEX_URL, SERVER_NAME="tenant-b.example.com"
        )
        # has_permission() denies (no membership on tenant B) —
        # redirected away from the index instead of rendering it.
        assert index_response.status_code == 302
        assert "login" in index_response["Location"]

    def test_tenant_schema_customer_credentials_rejected(
        self, tenant_a, bind_tenant_and_schema
    ):
        # Stands in for a tenant-schema customer: an ordinary,
        # non-staff UserAccount. PlatformStaffBackend only matches
        # PUBLIC-schema is_staff users, so this never authenticates.
        customer = UserAccountFactory(is_staff=False, plain_password="pw12345")
        bind_tenant_and_schema(tenant_a)

        client = Client()
        response = _login(
            client,
            username=customer.email,
            password="pw12345",
            server_name="tenant-a.example.com",
        )
        assert response.status_code == 200  # re-renders the login form
        assert response.context["form"].errors

    def test_superuser_passes_on_any_tenant_host(
        self, tenant_a, bind_tenant_and_schema
    ):
        superuser = UserAccountFactory(
            is_staff=True, is_superuser=True, plain_password="pw12345"
        )
        codes = enrol_staff_mfa(superuser)
        bind_tenant_and_schema(tenant_a)

        client = Client()
        _login(
            client,
            username=superuser.email,
            password="pw12345",
            server_name="tenant-a.example.com",
            otp=codes[0],
        )
        index_response = client.get(
            INDEX_URL, SERVER_NAME="tenant-a.example.com"
        )
        assert index_response.status_code == 200

    def test_superuser_gets_the_code_step_not_an_error_on_a_store_host(
        self, tenant_a, bind_tenant_and_schema
    ):
        superuser = UserAccountFactory(
            is_staff=True, is_superuser=True, plain_password="pw12345"
        )
        codes = enrol_staff_mfa(superuser)
        bind_tenant_and_schema(tenant_a)
        client = Client()

        first = _login(
            client,
            username=superuser.email,
            password="pw12345",
            server_name="tenant-a.example.com",
        )

        form = first.context["form"]
        assert first.status_code == 200
        assert form.step == "code"
        assert not form.errors
        assert (
            client.get(
                INDEX_URL, SERVER_NAME="tenant-a.example.com"
            ).status_code
            == 302
        )

        second = client.post(
            LOGIN_URL,
            {"step": "code", "otp_code": codes[0], "next": INDEX_URL},
            SERVER_NAME="tenant-a.example.com",
        )

        assert second.status_code == 302
        assert (
            client.get(
                INDEX_URL, SERVER_NAME="tenant-a.example.com"
            ).status_code
            == 200
        )

    def test_force_login_non_platform_backend_denied_even_for_staff_superuser(
        self, tenant_a, bind_tenant_and_schema
    ):
        """A session NOT authenticated via PlatformStaffBackend is
        denied regardless of is_staff/is_superuser — the backend-
        session guard is authoritative (closes the pk-collision
        ambiguity a plain role/flag check can't)."""
        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        bind_tenant_and_schema(tenant_a)

        client = Client()
        client.force_login(
            staff, backend="django.contrib.auth.backends.ModelBackend"
        )
        index_response = client.get(
            INDEX_URL, SERVER_NAME="tenant-a.example.com"
        )
        assert index_response.status_code == 302
        assert "login" in index_response["Location"]


class TestPlatformHostFlow:
    def test_bootstrap_platform_then_login_and_tenant_admin_writable(
        self, bind_tenant_and_schema
    ):
        call_command("bootstrap_platform", domain="platform.example.com")
        public_tenant = Tenant.objects.get(schema_name=get_public_schema_name())

        # Superuser: TenantAdmin requires real Django model permissions
        # (add_tenant/view_tenant/...) for ordinary staff — superusers
        # bypass that via ModelBackend.has_perm()'s short-circuit,
        # matching "superuser (public) ... sees /admin/tenant/tenant/".
        staff = UserAccountFactory(
            is_staff=True, is_superuser=True, plain_password="pw12345"
        )
        codes = enrol_staff_mfa(staff)
        # Mirrors what TenantMainMiddleware sets on the platform host —
        # connection.tenant is the resolved Tenant row, including for
        # the public schema (django_tenants sets request.tenant/
        # connection.tenant to the actual row regardless of schema).
        bind_tenant_and_schema(public_tenant)

        client = Client()
        response = _login(
            client,
            username=staff.email,
            password="pw12345",
            server_name="platform.example.com",
            otp=codes[0],
        )
        assert response.status_code == 302

        index_response = client.get(
            INDEX_URL, SERVER_NAME="platform.example.com"
        )
        assert index_response.status_code == 200

        # TenantAdmin.has_module_permission() gates on
        # connection.schema_name == "public" — the platform-host
        # surface where Tenant/TenantDomain/UserTenantMembership admin
        # is writable.
        tenant_changelist = reverse("admin:tenant_tenant_changelist")
        changelist_response = client.get(
            tenant_changelist, SERVER_NAME="platform.example.com"
        )
        assert changelist_response.status_code == 200


class TestAdminPasswordChange:
    """``MyAdminSite.password_change`` saves a platform-staff session's
    new password to the public-schema row — ``request.user`` is always
    that row for such a session, whichever schema the request's host
    resolved — while the page itself renders under the host's schema.
    The schema split needs real schemas; ``tests_mt/
    test_admin_password_change_on_a_store_host.py`` covers it.
    """

    def test_get_renders_form(self, tenant_a, bind_tenant_and_schema):
        staff = UserAccountFactory(is_staff=True, plain_password="pw12345")
        codes = enrol_staff_mfa(staff)
        UserTenantMembership.objects.create(
            user=staff,
            tenant=tenant_a,
            role=TenantMembershipRole.STAFF,
            is_active=True,
        )
        bind_tenant_and_schema(tenant_a)

        client = Client()
        _login(
            client,
            username=staff.email,
            password="pw12345",
            server_name="tenant-a.example.com",
            otp=codes[0],
        )
        response = client.get(
            "/admin/password_change/", SERVER_NAME="tenant-a.example.com"
        )
        assert response.status_code == 200

    def test_post_changes_password(self, tenant_a, bind_tenant_and_schema):
        staff = UserAccountFactory(is_staff=True, plain_password="pw12345")
        codes = enrol_staff_mfa(staff)
        UserTenantMembership.objects.create(
            user=staff,
            tenant=tenant_a,
            role=TenantMembershipRole.STAFF,
            is_active=True,
        )
        bind_tenant_and_schema(tenant_a)

        client = Client()
        _login(
            client,
            username=staff.email,
            password="pw12345",
            server_name="tenant-a.example.com",
            otp=codes[0],
        )
        response = client.post(
            "/admin/password_change/",
            {
                "old_password": "pw12345",
                "new_password1": "a-brand-new-passw0rd!",
                "new_password2": "a-brand-new-passw0rd!",
            },
            SERVER_NAME="tenant-a.example.com",
        )
        assert response.status_code == 302

        staff.refresh_from_db()
        assert staff.check_password("a-brand-new-passw0rd!")


def test_the_login_inputs_carry_unfolds_input_styling():
    """The form must build on ``unfold.forms.AuthenticationForm``: Django's
    own leaves the username and password inputs unstyled, and Unfold's CSS
    then draws them with no border at all (seen on production)."""
    request = RequestFactory().get("/admin/login/")
    request.session = SessionStore()
    form = PlatformAdminAuthenticationForm(request=request)

    for name in ("username", "password"):
        classes = form.fields[name].widget.attrs["class"].split()
        assert set(BASE_INPUT_CLASSES) <= set(classes), name
