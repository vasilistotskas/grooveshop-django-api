"""Every action of every admin runs only for who holds its permission.

Unfold serves ``actions_list``, ``actions_row`` and ``actions_detail``
as URLs of their own, behind the admin login and the ``permissions`` of
the action's decorator and nothing else. Until #646 eighty actions
declared none, so any signed-in member of a store's staff could run one
by its URL: a STAFF member started the ACS COD reconciliation and
reconciled a payout on a ledger only a platform superuser may open.

Every action is run against an identity that holds only ``view`` on its
model. What the real store roles may and may not do is in this
package's other modules.
"""

from __future__ import annotations

from types import MethodType
from typing import ClassVar, Protocol, runtime_checkable

import pytest
from django.contrib import admin as django_admin
from django.urls import reverse
from unfold.admin import ModelAdmin as UnfoldModelAdmin

from admin.base import BaseModelAdmin
from tests.integration.admin.action_permissions.support import (
    MODEL_PERMISSIONS,
    admin_request,
    signed_in,
    staff_holding,
)
from tests.utils.store_settings import (
    switch_every_feature_on,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@runtime_checkable
class _UnfoldActionMethod(Protocol):
    original_function_name: str


def _url_actions() -> dict[str, tuple]:
    """Every action Unfold serves at a URL of its own, on any admin built
    on Unfold's (a third-party one re-wrapped in ``admin.system`` too)."""
    found = {}
    for model_admin in django_admin.site._registry.values():
        if not isinstance(model_admin, UnfoldModelAdmin):
            continue
        slots = (
            ("actions_list", model_admin._get_base_actions_list()),
            ("actions_row", model_admin._get_base_actions_row()),
            ("actions_detail", model_admin._get_base_actions_detail()),
        )
        for slot, actions in slots:
            for action in actions:
                assert isinstance(action.method, MethodType)
                func = action.method.__func__
                assert isinstance(func, _UnfoldActionMethod)
                name = func.original_function_name
                label = f"{type(model_admin).__name__}.{name}"
                # A row action that is also a detail action is one URL.
                found[label] = (model_admin, slot, action)
    return found


def _bulk_actions() -> dict[str, tuple]:
    """Every action of a changelist's "Action" select."""
    found = {}
    for model_admin in django_admin.site._registry.values():
        if not isinstance(model_admin, BaseModelAdmin):
            continue
        for name in model_admin.actions or ():
            method = getattr(type(model_admin), name)
            found[f"{type(model_admin).__name__}.{name}"] = (
                model_admin,
                name,
                method,
            )
    return found


URL_ACTIONS = _url_actions()


BULK_ACTIONS = _bulk_actions()


def _declared(method) -> frozenset[str]:
    """The permissions an action's decorator was given; none at all for
    an action that declares nothing, which the tests below then fail."""
    return frozenset(getattr(method, "allowed_permissions", ()))


def _held_without(method) -> tuple[str, ...]:
    """What the refused identity holds: ``view``, or nothing where the
    action itself asks for no more than ``view``."""
    return () if _declared(method) == {"view"} else ("view",)


class TestEveryAction:
    @pytest.fixture(autouse=True)
    def _every_feature_on(self):
        """A feature that is off refuses its pages by itself; these are
        about the permission."""
        switch_every_feature_on()

    def test_the_walk_finds_the_actions(self):
        assert len(URL_ACTIONS) > 40
        assert len(BULK_ACTIONS) > 50

    @pytest.mark.parametrize("method", ["get", "post"])
    @pytest.mark.parametrize("label", sorted(URL_ACTIONS))
    def test_a_url_action_is_refused_without_its_permission(
        self, label, method
    ):
        model_admin, slot, action = URL_ACTIONS[label]
        user = staff_holding(model_admin.model, *_held_without(action.method))
        url = reverse(
            f"admin:{action.action_name}",
            args=[] if slot == "actions_list" else ["0"],
        )

        response = getattr(signed_in(user), method)(url)

        assert response.status_code == 403

    @pytest.mark.parametrize("label", sorted(BULK_ACTIONS))
    def test_a_bulk_action_is_not_offered_without_its_permission(self, label):
        model_admin, name, method = BULK_ACTIONS[label]
        user = staff_holding(model_admin.model, *_held_without(method))

        # ``response_action`` runs only what ``get_actions`` returns.
        assert name not in model_admin.get_actions(admin_request(user))

    @pytest.mark.parametrize(
        "label",
        sorted(
            label
            for label, (_admin, _slot, action) in URL_ACTIONS.items()
            if MODEL_PERMISSIONS.issuperset(_declared(action.method))
        ),
    )
    def test_a_url_action_is_offered_to_who_may_use_it(self, label):
        model_admin, slot, action = URL_ACTIONS[label]
        request = admin_request(UserAccountFactory(admin=True))
        offered = {
            "actions_list": model_admin.get_actions_list,
            "actions_row": model_admin.get_actions_row,
            "actions_detail": lambda r: model_admin.get_actions_detail(r, "0"),
        }[slot](request)

        assert action.action_name in {a.action_name for a in offered}

    @pytest.mark.parametrize(
        "label",
        sorted(
            label
            for label, (_admin, _name, method) in BULK_ACTIONS.items()
            if MODEL_PERMISSIONS.issuperset(_declared(method))
        ),
    )
    def test_a_bulk_action_is_offered_to_who_may_use_it(self, label):
        model_admin, name, _method = BULK_ACTIONS[label]
        request = admin_request(UserAccountFactory(admin=True))

        assert name in model_admin.get_actions(request)

    @pytest.mark.parametrize(
        "label",
        sorted(
            label
            for label, (_admin, slot, _action) in URL_ACTIONS.items()
            if slot == "actions_detail"
        ),
    )
    def test_a_detail_action_permission_reads_no_object(self, label):
        """Unfold hands a detail action's permission method the object id
        from the URL, a string, as ``obj`` (and a row action nothing at
        all), never the object (``unfold.decorators.action``). A check that
        reads the object would be judging a string, so none may: it uses
        the id to look the row up, or ignores it."""
        model_admin, _slot, action = URL_ACTIONS[label]
        request = admin_request(UserAccountFactory(admin=True))

        _ObjectId.reads.clear()
        for permission in _declared(action.method):
            if "." not in permission:
                checker = getattr(model_admin, f"has_{permission}_permission")
                checker(request, _ObjectId("0"))

        read = sorted(set(_ObjectId.reads) - ORM_VALUE_PROBES)
        assert read == [], (
            f"{label}: a permission method read obj.{read}, "
            "but Unfold passes a detail action the object id, a string. "
            "Take it as ``object_id`` and look the row up, as "
            "``OrderAdmin.has_confirm_payment_permission`` does."
        )


# What Django's ORM asks of a value it filters on (``pk=object_id``): the
# one use of an object id a permission method may make.
ORM_VALUE_PROBES = frozenset(
    {"resolve_expression", "get_source_expressions", "_meta"}
)


class _ObjectId(str):
    """An object id as Unfold passes it. It is used as an id (a query
    value), so an attribute read answers ``AttributeError``, the way a
    string does, and is written down."""

    reads: ClassVar[list[str]] = []

    def __getattribute__(self, name):
        if name.startswith("__"):
            return super().__getattribute__(name)
        _ObjectId.reads.append(name)
        raise AttributeError(name)
