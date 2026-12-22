"""Signing in and asking the admin, shared by the action permission tests."""

from __future__ import annotations

from django.contrib.auth import get_permission_codename
from django.contrib.auth.models import Permission
from django.test import Client, RequestFactory

from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from user.factories.account import UserAccountFactory

MODEL_PERMISSIONS = frozenset({"view", "add", "change", "delete"})


def signed_in(user) -> Client:
    client = Client()
    client.force_login(user, backend=PLATFORM_STAFF_BACKEND_PATH)
    return client


def staff_holding(model, *actions: str):
    """A staff identity with exactly these permissions on ``model``."""
    user = UserAccountFactory(is_staff=True)
    opts = model._meta
    user.user_permissions.set(
        Permission.objects.filter(
            content_type__app_label=opts.app_label,
            codename__in=[
                get_permission_codename(action, opts) for action in actions
            ],
        )
    )
    assert user.user_permissions.count() == len(actions)
    return user


def admin_request(user):
    request = RequestFactory().get("/admin/")
    request.user = user
    return request


# Unfold's dialog form runs the action only for a submitted form.
DIALOG = {"_form_submitted": "true"}


STORE_ROLES = [
    TenantMembershipRole.STAFF,
    TenantMembershipRole.ADMIN,
    TenantMembershipRole.OWNER,
]
