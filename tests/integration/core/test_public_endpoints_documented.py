"""A public operation is documented as callable without a sign-in.

drf-spectacular lists ``{}``, the no-credentials alternative, in an
operation's ``security`` only when it can see that anyone may call it
(``AllowAny``). A view that admits a guest any other way was documented
as needing a token, and a client generated from the document (the
storefront, an agent) would hold back a call that works.
``core.api.schema.AutoSchema.get_auth`` closes that with
``core.api.permissions.admits_anonymous``.

What this test holds: every permission class any operation runs is
classified, as one that admits an anonymous caller (``AllowAny`` or the
``admits_anonymous`` marker), one that requires a sign-in
(`SIGN_IN_REQUIRED`, subclasses included), one covered by a credential of
its own (`CREDENTIAL_OF_ITS_OWN`) or one that admits a guest on a read only
(`READ_ONLY_FOR_ANONYMOUS`), so a new class is a decision a person
makes; an operation whose classes all admit a guest lists ``{}``; one that
runs a sign-in class never does; no view has an empty list. Whether a
marker is true of a class's ``has_permission`` is read in review, not here.
"""

from __future__ import annotations

import re
from unittest import mock

import pytest
from allauth.idp.oidc.contrib.rest_framework.permissions import TokenPermission
from drf_spectacular.settings import spectacular_settings
from rest_framework.permissions import (
    SAFE_METHODS,
    AllowAny,
    IsAdminUser,
    IsAuthenticated,
    IsAuthenticatedOrReadOnly,
)

from agent.staff_auth import HasStaffScope
from core.api.permissions import (
    IsOwnerOrAdmin,
    IsPlatformSuperuser,
    IsStoreStaff,
    StoreStaffChangePermission,
    StoreStaffModelPermissions,
)
from core.api.schema import AutoSchema
from tenant.internal import IsInternalCaller
from tests.utils.openapi import STORE_URLCONF

ANONYMOUS = {}

#: A class that refuses a caller who is not signed in; a subclass counts.
SIGN_IN_REQUIRED = {
    HasStaffScope,
    IsAdminUser,
    IsAuthenticated,
    IsOwnerOrAdmin,
    IsPlatformSuperuser,
    IsStoreStaff,
    StoreStaffChangePermission,
    StoreStaffModelPermissions,
    TokenPermission,
}

#: Anonymous on a safe method only: drf-spectacular lists ``{}`` for it
#: itself (``AutoSchema.get_auth`` keeps what it adds), and a write through
#: it needs a sign-in (`test_a_write_through_read_only_anonymous_access...`).
READ_ONLY_FOR_ANONYMOUS = {IsAuthenticatedOrReadOnly}

#: A class that is neither: it answers 404 to a request without the
#: internal-services token (``X-Internal-Token``, the credential its
#: operations document as ``internalToken``), so ``{}`` would be false.
CREDENTIAL_OF_ITS_OWN = {IsInternalCaller}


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


def _admits_anonymous_class(permission: type) -> bool:
    return issubclass(permission, AllowAny) or getattr(
        permission, "admits_anonymous", False
    )


def _admits_anonymous(permissions: tuple[type, ...]) -> bool:
    return bool(permissions) and all(
        _admits_anonymous_class(p) for p in permissions
    )


def _requires_sign_in(permission: type) -> bool:
    return issubclass(permission, tuple(SIGN_IN_REQUIRED))


def test_every_permission_class_is_classified(operations):
    unclassified = sorted(
        f"{p.__module__}.{p.__qualname__}"
        for p in {p for perms, _ in operations.values() for p in perms}
        if not (
            _admits_anonymous_class(p)
            or _requires_sign_in(p)
            or issubclass(p, tuple(CREDENTIAL_OF_ITS_OWN))
            or issubclass(p, tuple(READ_ONLY_FOR_ANONYMOUS))
        )
    )

    assert unclassified == [], (
        "say who each one admits: set admits_anonymous = True if its "
        "has_permission can pass a caller who is not signed in, else add "
        "it to SIGN_IN_REQUIRED (or CREDENTIAL_OF_ITS_OWN, or "
        "READ_ONLY_FOR_ANONYMOUS)"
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
        if any(_requires_sign_in(p) for p in perms)
    ]

    assert needing, "the builder, order and account routes need a sign-in"
    assert [key for key, security in needing if ANONYMOUS in security] == []


def test_a_write_through_read_only_anonymous_access_needs_a_sign_in(
    operations,
):
    wrongly_public = sorted(
        (method, path)
        for (method, path), (perms, security) in operations.items()
        if method.upper() not in SAFE_METHODS
        and any(issubclass(p, tuple(READ_ONLY_FOR_ANONYMOUS)) for p in perms)
        and ANONYMOUS in security
    )

    assert wrongly_public == []
