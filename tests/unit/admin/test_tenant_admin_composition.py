"""``TenantAdmin`` is built from a mixin, and the mixin has to be in.

The store admin's lifecycle actions live in ``TenantActionsMixin``
(``tenant.admin.tenant_actions``), and Unfold finds each by name on the
admin instance: ``getattr(admin, name)`` for an action a list names, and
``getattr(admin, "has_<permission>_permission")`` for every permission the
action's decorator declares, all of which must pass
(``unfold.admin.mixins.action_model_admin``, ``unfold.decorators.action``). A
mixin dropped from ``TenantAdmin``'s bases is not an import error: the
action only fails when someone uses it.
"""

from __future__ import annotations

import pytest
from django.contrib import admin as django_admin

from tenant.admin.tenant import TenantAdmin
from tenant.admin.tenant_actions import TenantActionsMixin
from tenant.models import Tenant
from tests.unit.admin.test_actions_declare_permissions import _slot_entries

ACTIONS = (
    "provision_stripe_webhook",
    "export_tenant_data_action",
    "suspend_tenants",
    "activate_tenants",
    "destroy_tenants",
)


@pytest.fixture
def tenant_admin() -> TenantAdmin:
    model_admin = django_admin.site._registry[Tenant]
    assert isinstance(model_admin, TenantAdmin)
    return model_admin


def test_tenant_admin_has_the_actions_mixin_as_a_base():
    assert TenantActionsMixin in TenantAdmin.__bases__


@pytest.mark.parametrize("name", ACTIONS)
def test_each_action_is_a_method_of_the_mixin(name):
    assert callable(getattr(TenantActionsMixin, name))
    assert name not in vars(TenantAdmin)


def test_every_listed_action_resolves_to_a_callable(tenant_admin):
    unresolved = sorted(
        name
        for name in _slot_entries(tenant_admin)
        if not callable(getattr(tenant_admin, name, None))
    )

    assert unresolved == []


def test_every_permission_an_action_declares_has_its_method(tenant_admin):
    missing = sorted(
        f"{name}: has_{permission}_permission"
        for name in _slot_entries(tenant_admin)
        for permission in getattr(
            getattr(tenant_admin, name), "allowed_permissions", ()
        )
        if "." not in permission
        and not callable(
            getattr(tenant_admin, f"has_{permission}_permission", None)
        )
    )

    assert missing == []


def test_the_actions_list_names_every_action_of_the_mixin(tenant_admin):
    assert set(ACTIONS) <= _slot_entries(tenant_admin)
