"""``OrderAdmin`` is built from mixins, and every one of them has to be in.

The order admin's actions live in mixin classes, one per concern
(``order.admin.order_*``), and Unfold finds each by name on the admin
instance: ``getattr(admin, name)`` for an action a list names, and
``getattr(admin, "has_<permission>_permission")`` for every permission the
action's decorator declares, all of which must pass
(``unfold.admin.mixins.action_model_admin``, ``unfold.decorators.action``). A
mixin dropped from ``OrderAdmin``'s bases is not an import error: the
action only fails when someone opens the order page.
"""

from __future__ import annotations

import pytest
from django.contrib import admin as django_admin

from order.admin.order import OrderAdmin
from order.admin.order_displays import OrderDisplaysMixin
from order.admin.order_email_again import OrderEmailAgainMixin
from order.admin.order_fiscal_actions import OrderFiscalActionsMixin
from order.admin.order_payment_actions import OrderPaymentActionsMixin
from order.admin.order_status_actions import OrderStatusActionsMixin
from order.models.order import Order
from tests.unit.admin.test_actions_declare_permissions import _slot_entries

MIXINS = (
    OrderDisplaysMixin,
    OrderEmailAgainMixin,
    OrderStatusActionsMixin,
    OrderPaymentActionsMixin,
    OrderFiscalActionsMixin,
)


@pytest.fixture
def order_admin() -> OrderAdmin:
    model_admin = django_admin.site._registry[Order]
    assert isinstance(model_admin, OrderAdmin)
    return model_admin


@pytest.mark.parametrize("mixin", MIXINS)
def test_order_admin_has_each_mixin_as_a_base(mixin):
    assert mixin in OrderAdmin.__bases__


def test_every_listed_action_resolves_to_a_callable(order_admin):
    unresolved = sorted(
        name
        for name in _slot_entries(order_admin)
        if not callable(getattr(order_admin, name, None))
    )

    assert unresolved == []


def test_every_permission_an_action_declares_has_its_method(order_admin):
    missing = sorted(
        f"{name}: has_{permission}_permission"
        for name in _slot_entries(order_admin)
        for permission in getattr(
            getattr(order_admin, name), "allowed_permissions", ()
        )
        if "." not in permission
        and not callable(
            getattr(order_admin, f"has_{permission}_permission", None)
        )
    )

    assert missing == []


def _slot_names(model_admin, slot: str) -> set[str]:
    """The action names one slot lists, dropdown items included."""
    names = set()
    for entry in getattr(model_admin, slot, None) or []:
        if isinstance(entry, dict):
            names.update(entry.get("items", ()))
        elif isinstance(entry, str):
            names.add(entry)
    return names


@pytest.mark.parametrize("slot", ["actions", "actions_detail", "actions_row"])
def test_the_slots_name_actions(order_admin, slot):
    """A guard that walked an empty slot would pass with every action gone,
    and so would one whose only entry is an empty dropdown."""
    assert _slot_names(order_admin, slot) != set()


@pytest.mark.parametrize(
    "mixin",
    [
        OrderEmailAgainMixin,
        OrderStatusActionsMixin,
        OrderPaymentActionsMixin,
        OrderFiscalActionsMixin,
    ],
)
def test_each_actions_mixin_has_a_listed_action(order_admin, mixin):
    """A mixin whose actions were all dropped from the slots would leave
    the resolution guards above nothing of its own to check."""
    assert set(vars(mixin)) & _slot_entries(order_admin) != set()
