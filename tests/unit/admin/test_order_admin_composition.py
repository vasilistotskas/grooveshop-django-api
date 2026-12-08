"""``OrderAdmin`` is built from mixins, and every one of them has to be in.

The order admin's actions live in mixin classes, one per concern
(``order.admin.order_*``), and Unfold finds each by name on the admin
instance: ``getattr(admin, name)`` for an action a list names, and
``getattr(admin, "has_<permission>_permission")`` for every permission the
action's decorator declares, all of which must pass
(``unfold.mixins.action_model_admin``, ``unfold.decorators.action``). A
mixin dropped from ``OrderAdmin``'s bases is not an import error: the
action only fails when someone opens the order page.
"""

from __future__ import annotations

import pytest
from django.contrib import admin as django_admin

from order.admin.order import OrderAdmin
from order.admin.order_displays import OrderDisplaysMixin
from order.admin.order_fiscal_actions import OrderFiscalActionsMixin
from order.admin.order_payment_actions import OrderPaymentActionsMixin
from order.admin.order_status_actions import OrderStatusActionsMixin
from order.models.order import Order
from tests.unit.admin.test_actions_declare_permissions import _slot_entries

MIXINS = (
    OrderDisplaysMixin,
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


@pytest.mark.parametrize("slot", ["actions", "actions_detail", "actions_row"])
def test_the_slots_name_actions(order_admin, slot):
    """A guard that walked an empty slot would pass with every action gone."""
    assert getattr(order_admin, slot)
