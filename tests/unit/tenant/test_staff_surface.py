"""Where a store takes a platform identity (``outside_staff_surface``): the
same answer for every role, since the rule reads the view alone."""

from __future__ import annotations

import pytest
from django.test import RequestFactory
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.views import APIView

from tenant.enum import TenantMembershipRole
from tenant.membership import outside_staff_surface
from tests.utils.staff import (
    StaffSurfaceView,
    bind_store_tenant,
    stamp_platform_identity,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory


class _Undeclared(APIView):
    permission_classes = [AllowAny]


class _Mixed(APIView):
    permission_classes = [AllowAny]
    staff_actions = frozenset({"list"})


class _MixedFunction(APIView):
    """A view without actions, declared by its method."""

    permission_classes = [AllowAny]
    staff_actions = frozenset({"get"})


def _request(view_class, action=None) -> Request:
    view = view_class()
    view.action = action
    return Request(
        RequestFactory().get("/api/v1/product"),
        parser_context={"view": view},
    )


def _answers(user) -> list[bool]:
    return [
        outside_staff_surface(request, user)
        for request in (
            _request(_Undeclared),
            _request(StaffSurfaceView),
            _request(_Mixed, "list"),
            _request(_Mixed, "create"),
        )
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("kind", [*TenantMembershipRole.values, "superuser"])
def test_a_platform_identity_signs_in_on_staff_surfaces_only(kind):
    tenant = store_tenant("staff_surfaces")
    if kind == "superuser":
        user = stamp_platform_identity(
            UserAccountFactory(is_staff=True, is_superuser=True)
        )
    else:
        user = store_staff(tenant, role=kind)

    on_the_platform = _answers(user)
    previous = bind_store_tenant(tenant)
    try:
        on_the_store = _answers(user)
    finally:
        unbind_store_tenant(previous)

    assert on_the_platform == [False, False, False, False]
    assert on_the_store == [True, False, False, True]


@pytest.mark.django_db
def test_head_reads_what_get_reads():
    tenant = store_tenant("staff_surfaces_head")
    user = store_staff(tenant)
    view = _MixedFunction()
    request = Request(
        RequestFactory().head("/api/v1/product"),
        parser_context={"view": view},
    )

    previous = bind_store_tenant(tenant)
    try:
        outside = outside_staff_surface(request, user)
    finally:
        unbind_store_tenant(previous)

    assert outside is False


@pytest.mark.django_db
def test_a_customer_is_outside_no_surface():
    customer = UserAccountFactory()
    previous = bind_store_tenant(store_tenant("staff_surfaces_shopper"))
    try:
        answers = _answers(customer)
    finally:
        unbind_store_tenant(previous)

    assert answers == [False, False, False, False]
