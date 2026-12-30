"""Helpers for tests that need a real STORE STAFF identity.

``is_store_staff`` (``tenant.membership``) grants only to a user object
that carries the platform provenance stamp AND holds a staff-capable
membership in the tenant bound to the connection. The main test lane
strips ``TenantMainMiddleware``, so tests bind the tenant themselves
(``bind_tenant`` fixture in ``tests/conftest.py`` or
``connection.tenant = ...`` in ``setUp``) and build the identity here.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.contrib.auth import SESSION_KEY
from django.db import connection
from django_tenants.utils import get_public_schema_name, schema_context
from rest_framework.request import Request
from rest_framework.views import APIView

from builder import staff_session
from core.api.permissions import IsStoreStaff
from core.session_store import SessionStore
from tenant.auth_backends import PLATFORM_IDENTITY_ATTR
from tenant.enum import TenantMembershipRole
from tenant.models import Tenant, UserTenantMembership
from user.factories.account import UserAccountFactory


def store_tenant(schema_name: str, **kwargs) -> Tenant:
    """Persist a ``Tenant`` row; no Postgres schema is created, because
    ``tests/conftest.py`` turns ``Tenant.auto_create_schema`` off for the
    whole suite."""
    slug = schema_name.replace("_", "-")
    return Tenant.objects.create(
        schema_name=schema_name,
        name=kwargs.pop("name", slug),
        slug=kwargs.pop("slug", slug),
        owner_email=kwargs.pop("owner_email", f"owner-{slug}@example.com"),
        store_name=kwargs.pop("store_name", f"{slug} store"),
        **kwargs,
    )


def bind_store_tenant(tenant: Tenant | None):
    """Bind *tenant* to the connection; returns the state to restore.

    Goes through the django-tenants API rather than assigning
    ``connection.tenant`` directly: any code path that re-enters
    ``schema_context`` (order signals do) restores the connection with
    ``set_tenant(previous)`` on exit, which also rewrites
    ``connection.schema_name``. Restoring only the attribute afterwards
    would leave the schema name pointing at the test tenant, and the
    next ``Tenant.save()`` in the process would refuse to run outside
    the public schema. Pass the return value to ``unbind_store_tenant``.
    """
    previous = getattr(connection, "tenant", None)
    if tenant is None:
        connection.set_schema_to_public()
    else:
        connection.set_tenant(tenant)
    return previous


def unbind_store_tenant(previous) -> None:
    if previous is None:
        connection.set_schema_to_public()
    else:
        connection.set_tenant(previous)


def admin_request(user) -> Any:
    """What the page builder's ticket reads of an admin request: *user*,
    signed in to a session that is stored."""
    session = SessionStore()
    session[SESSION_KEY] = str(user.pk)
    session.save()
    return SimpleNamespace(user=user, session=session)


def builder_ticket(user) -> str:
    """A page builder ticket of *user*, signed in to the admin."""
    return staff_session.mint_ticket(admin_request(user))


class StaffSurfaceView(APIView):
    """A view a platform identity signs in on, for a test that runs an
    authenticator without one of the real views."""

    permission_classes = [IsStoreStaff]


def staff_surface(django_request) -> Request:
    """*django_request* as the DRF request of a staff surface."""
    return Request(django_request, parser_context={"view": StaffSurfaceView()})


def stamp_platform_identity(user):
    """Mark *user* as loaded from the public schema, as the platform
    staff backend and the staff token authentication do."""
    setattr(user, PLATFORM_IDENTITY_ATTR, True)
    return user


def enrol_staff_mfa(user) -> list[str]:
    """Give a staff account an authenticator, as the first login does, and
    return its recovery codes: every staff sign-in asks for a code
    (``admin.staff_mfa``)."""
    with schema_context(get_public_schema_name()):
        TOTP.activate(user, generate_totp_secret())
        return RecoveryCodes.activate(user).generate_codes()


def staff_sign_in(
    client,
    user,
    password: str,
    *,
    login_url: str = "/admin/login/",
    next_url: str = "/admin/",
    **extra,
):
    """Sign *user* in the way a browser does, with both factors (the account
    gets its authenticator here); the last answer is returned."""
    code = enrol_staff_mfa(user)[0]
    client.post(
        login_url,
        {"step": "password", "username": user.email, "password": password},
        **extra,
    )
    return client.post(
        login_url,
        {"step": "code", "otp_code": code, "next": next_url},
        **extra,
    )


def store_staff(
    tenant: Tenant,
    role: str = TenantMembershipRole.STAFF,
    **user_kwargs,
):
    """A stamped platform identity with an active *role* in *tenant*.

    ``APIClient.force_authenticate(user=...)`` keeps the stamped object,
    so the identity survives into ``request.user``.
    """
    user = UserAccountFactory(is_staff=True, **user_kwargs)
    UserTenantMembership.objects.create(
        user=user, tenant=tenant, role=role, is_active=True
    )
    return stamp_platform_identity(user)
