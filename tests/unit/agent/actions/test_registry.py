"""``agent.actions.registry``: what a declaration must say before an AI
app is offered it."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import ImproperlyConfigured
from django.utils import translation
from rest_framework import serializers

from agent.actions.registry import (
    REGISTRY,
    VERSION_LENGTH,
    Action,
    Registry,
)
from agent.enum import Tier
from tests.utils.agent_actions import (
    SET_STOCK,
    SetStockInputSerializer,
    SetStockOutputSerializer,
    declared,
    set_stock,
)


def _refused(*actions: Action) -> str:
    with pytest.raises(ImproperlyConfigured) as raised:
        Registry(actions)
    return str(raised.value)


class TestDeclaration:
    @pytest.mark.parametrize("missing", ["permission", "tier"])
    def test_permission_and_tier_cannot_be_left_out(self, missing):
        fields = {
            "name": "set_stock",
            "title": "t",
            "description": "d",
            "scope": SET_STOCK.scope,
            "permission": SET_STOCK.permission,
            "tier": Tier.A,
            "input_serializer": SetStockInputSerializer,
            "output_serializer": SetStockOutputSerializer,
            "run": set_stock,
        }
        del fields[missing]
        with pytest.raises(TypeError, match=missing):
            Action(**fields)

    def test_a_declared_action_is_accepted(self):
        registry = Registry([SET_STOCK])

        assert registry.get("set_stock") is SET_STOCK
        assert list(registry) == [SET_STOCK]
        assert registry.get("nothing") is None


class TestRefusals:
    def test_an_empty_permission(self):
        assert "app_label.codename" in _refused(declared(permission=""))

    @pytest.mark.parametrize(
        "permission", ["change_product", "product.", "Product.change"]
    )
    def test_a_permission_out_of_form(self, permission):
        assert "app_label.codename" in _refused(declared(permission=permission))

    def test_an_unknown_scope(self):
        assert "not a staff scope" in _refused(
            declared(scope="admin:everything:write")
        )

    def test_a_read_scope(self):
        assert "not a write scope" in _refused(
            declared(scope="admin:catalog:read")
        )

    @pytest.mark.parametrize("tier", [Tier.B, Tier.C])
    def test_a_tier_that_needs_a_proposal(self, tier):
        assert "needs proposals (django#987)" in _refused(declared(tier=tier))

    @pytest.mark.parametrize(
        "name", ["SetStock", "set-stock", "_set", "s", "x" * 65, "1set"]
    )
    def test_a_name_that_is_no_tool_name(self, name):
        assert "name must match" in _refused(declared(name=name))

    def test_a_duplicate_name(self):
        assert "the name is taken" in _refused(SET_STOCK, declared())

    def test_an_audit_field_that_holds_text(self):
        assert "does not hold ids" in _refused(
            declared(audit_fields=("staff_note",))
        )

    def test_an_audit_field_that_holds_an_object(self):
        assert "does not hold ids" in _refused(
            declared(audit_fields=("restock_window",))
        )

    def test_an_audit_field_that_is_no_input(self):
        assert "is not an input field" in _refused(
            declared(audit_fields=("product_id",))
        )

    def test_an_audit_field_read_from_another_source(self):
        class Renamed(serializers.Serializer):
            item = serializers.IntegerField(source="product")

        assert "reads another source" in _refused(
            declared(input_serializer=Renamed, audit_fields=("item",))
        )

    def test_every_problem_is_named_at_once(self):
        message = _refused(declared(permission="", tier=Tier.B))

        assert "app_label.codename" in message
        assert "django#987" in message


class TestCatalogueVersion:
    def test_it_is_stable_and_short(self):
        first = Registry([SET_STOCK]).catalogue().version

        assert first == Registry([SET_STOCK]).catalogue().version
        assert len(first) == VERSION_LENGTH

    def test_it_moves_with_any_action(self):
        before = Registry([SET_STOCK]).catalogue().version

        assert before != Registry([declared(title="other")]).catalogue().version
        assert (
            before
            != Registry([SET_STOCK, declared(name="set_stock_too")])
            .catalogue()
            .version
        )

    def test_each_language_has_its_own_catalogue(self):
        registry = Registry([SET_STOCK])

        with translation.override("el"):
            greek = registry.catalogue()
        with translation.override("en"):
            english = registry.catalogue()

        assert greek is not english
        with translation.override("el"):
            assert registry.catalogue() is greek


@pytest.mark.django_db
def test_every_action_names_a_permission_that_exists():
    """``TenantRolePermissionBackend`` answers a string check, so a typo
    would deny every role silently: each permission must be a real one."""

    def missing(registry) -> list[str]:
        return [
            action.permission
            for action in registry
            if not Permission.objects.filter(
                content_type__app_label=action.permission.split(".")[0],
                codename=action.permission.split(".")[1],
            ).exists()
        ]

    assert missing(REGISTRY) == []
    assert missing(Registry([SET_STOCK])) == []
    assert missing(Registry([declared(permission="product.fly_product")])) == [
        "product.fly_product"
    ]
