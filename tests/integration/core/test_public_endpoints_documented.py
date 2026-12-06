"""Every public operation is documented as callable without a sign-in.

drf-spectacular lists ``{}``, the no-credentials alternative, in an
operation's ``security`` only when it can see that anyone may call it
(``AllowAny``). A view that says "anyone" any other way was documented
as needing a token, and a client generated from the document (the
storefront, an agent) would hold back a call that works.
``core.api.schema.AutoSchema.get_auth`` closes that with
``core.api.permissions.admits_anonymous``; this test holds every view to it.
"""

from __future__ import annotations

import re
from unittest import mock

import pytest
from drf_spectacular.settings import spectacular_settings
from rest_framework.permissions import IsAuthenticated

from core.api.permissions import (
    IsOwnerOrAdmin,
    IsPlatformSuperuser,
    IsStoreStaff,
    StoreStaffChangePermission,
    StoreStaffModelPermissions,
)
from core.api.schema import AutoSchema
from tests.utils.openapi import STORE_URLCONF

ANONYMOUS = {}

#: A class that refuses a caller who is not signed in.
SIGN_IN_REQUIRED = {
    IsAuthenticated,
    IsOwnerOrAdmin,
    IsPlatformSuperuser,
    IsStoreStaff,
    StoreStaffChangePermission,
    StoreStaffModelPermissions,
}


@pytest.fixture(scope="module")
def operations() -> dict[tuple[str, str], tuple[tuple[type, ...], list]]:
    """Each operation of the store's document as ``(method, path)`` ->
    (the permission classes its view runs for that action, its ``security``
    as the document lists it), read from one generation of the document."""
    seen: dict[tuple[str, str], tuple[tuple[type, ...], list]] = {}
    real = AutoSchema.get_auth

    def record(self):
        security = real(self)
        key = (self.method.lower(), re.sub(r"\{[^}]*\}", "{}", self.path))
        permissions = tuple(type(p) for p in self.view.get_permissions())
        seen[key] = (permissions, security)
        return security

    generator = spectacular_settings.DEFAULT_GENERATOR_CLASS(
        urlconf=STORE_URLCONF
    )
    with mock.patch.object(AutoSchema, "get_auth", record):
        document = generator.get_schema(request=None, public=True)
    documented = {
        (method, re.sub(r"\{[^}]*\}", "{}", path))
        for path, item in document["paths"].items()
        for method in item
        if method != "parameters"
    }
    assert documented == set(seen), "every operation reaches get_auth once"
    return seen


def _admits_anonymous(permissions: tuple[type, ...]) -> bool:
    """Read from the classes' own code, not from the marker the schema
    reads: a class that is not ``AllowAny`` and has no marker is judged
    here by name, so a new one that lets a guest through is a decision a
    person makes (add the marker, or add it to ``SIGN_IN_REQUIRED``)."""
    return bool(permissions) and all(
        p.__name__ == "AllowAny" or getattr(p, "admits_anonymous", False)
        for p in permissions
    )


def test_no_view_runs_an_empty_permission_list(operations):
    empty = sorted(key for key, (perms, _) in operations.items() if not perms)

    assert empty == [], (
        "spell it [AllowAny]: spectacular cannot see an empty list"
    )


def test_an_operation_anyone_may_call_lists_the_anonymous_alternative(
    operations,
):
    missing = sorted(
        key
        for key, (perms, security) in operations.items()
        if _admits_anonymous(perms) and ANONYMOUS not in security
    )

    assert missing == []


PUBLIC_BY_NAME = [
    # guest checkout and the guest's uuid actions
    ("post", "/api/v1/order"),
    ("get", "/api/v1/order/uuid/{}"),
    ("post", "/api/v1/order/lookup"),
    ("get", "/api/v1/order/viva_return"),
    ("get", "/api/v1/shipping/acs/shipments/{}/label.pdf"),
    # a feature gate alone, and the two email confirmations
    ("post", "/api/v1/feedback"),
    ("get", "/api/v1/product/attribute"),
    ("post", "/api/v1/product/alert/confirm/{}"),
    ("post", "/api/v1/user/subscription/confirm/{}"),
]


@pytest.mark.parametrize(("method", "path"), PUBLIC_BY_NAME)
def test_known_public_operations_list_the_anonymous_alternative(
    operations, method, path
):
    assert ANONYMOUS in operations[(method, path)][1]


def test_an_operation_that_needs_a_sign_in_does_not_list_the_anonymous_one(
    operations,
):
    needing = [
        (key, security)
        for key, (perms, security) in operations.items()
        if SIGN_IN_REQUIRED.intersection(perms)
    ]

    assert needing, "the builder, order and account routes need a sign-in"
    assert [key for key, security in needing if ANONYMOUS in security] == []
