"""``agent.actions.registry``: what a declaration must say before an AI
app is offered it."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import ImproperlyConfigured
from django.utils import translation
from rest_framework import serializers

from agent.actions.areas import REGISTRY
from agent.actions.registry import (
    VERSION_LENGTH,
    Action,
    Registry,
)
from agent.enum import Tier
from agent.staff import (
    SCOPE_STAFF_BUILDER_WRITE,
    SCOPE_STAFF_CATALOG_READ,
    STAFF_SCOPE_PERMISSIONS,
    STAFF_WRITE_SCOPES,
    WriteScope,
)
from product.models.product import Product
from tests.utils.agent_actions import (
    OWNER_ONLY_PERMISSION,
    SET_ALERT_LEVEL,
    TEST_SCOPE,
    SetAlertLevelInputSerializer,
    SetAlertLevelOutputSerializer,
    declared,
    set_alert_level,
    with_test_scope,
)


@pytest.fixture(autouse=True)
def _test_scope():
    with with_test_scope():
        yield


def _refused(*actions: Action) -> str:
    with pytest.raises(ImproperlyConfigured) as raised:
        Registry(actions)
    return str(raised.value)


class TestDeclaration:
    @pytest.mark.parametrize(
        "missing",
        ["permission", "tier", "destructive_hint", "idempotent_hint"],
    )
    def test_what_only_the_action_knows_cannot_be_left_out(self, missing):
        fields = {
            "name": "set_alert_level",
            "title": "t",
            "description": "d",
            "scope": SET_ALERT_LEVEL.scope,
            "permission": SET_ALERT_LEVEL.permission,
            "tier": Tier.A,
            "input_serializer": SetAlertLevelInputSerializer,
            "output_serializer": SetAlertLevelOutputSerializer,
            "run": set_alert_level,
            "destructive_hint": True,
            "idempotent_hint": True,
        }
        del fields[missing]
        with pytest.raises(TypeError, match=missing):
            Action(**fields)

    def test_a_declared_action_is_accepted(self):
        registry = Registry([SET_ALERT_LEVEL])

        assert registry.get("set_alert_level") is SET_ALERT_LEVEL
        assert list(registry) == [SET_ALERT_LEVEL]
        assert registry.get("nothing") is None

    def test_any_permission_inside_the_scope_area_is_accepted(self):
        Registry([declared(permission=OWNER_ONLY_PERMISSION)])

    def test_an_audit_field_of_many_related_ids_is_accepted(self):
        class Many(serializers.Serializer):
            products = serializers.PrimaryKeyRelatedField(
                many=True, queryset=Product.objects.all()
            )

        Registry([declared(input_serializer=Many, audit_fields=("products",))])

    def test_a_known_store_feature_is_accepted(self):
        Registry([declared(features=("newsletter",))])


class TestRefusals:
    def test_an_empty_permission(self):
        assert "app_label.codename" in _refused(declared(permission=""))

    @pytest.mark.parametrize(
        "permission", ["change_product", "product.", "Product.change"]
    )
    def test_a_permission_out_of_form(self, permission):
        assert "app_label.codename" in _refused(declared(permission=permission))

    @pytest.mark.parametrize(
        "permission", ["order.change_order", "builder.change_builderdocument"]
    )
    def test_a_permission_outside_the_scope_area(self, permission):
        """A scope opens one area: an action under it cannot name another
        app's permission, whatever the role would allow."""
        assert (
            f"outside the apps {TEST_SCOPE!r} covers (product, texts)"
            in _refused(declared(permission=permission))
        )

    def test_a_permission_outside_the_builder_area(self):
        assert "covers (builder)" in _refused(
            declared(
                scope=SCOPE_STAFF_BUILDER_WRITE,
                permission="product.change_product",
            )
        )

    def test_a_tier_above_the_scope_ceiling(self):
        assert "above the ceiling of 'admin:test:write' (A)" in _refused(
            declared(tier=Tier.B)
        )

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
        """Even under a scope whose ceiling would allow it."""
        STAFF_WRITE_SCOPES[TEST_SCOPE] = WriteScope(
            frozenset({"product", "texts"}), Tier.C
        )

        message = _refused(declared(tier=tier))

        assert "needs proposals (django#987)" in message
        assert "ceiling" not in message

    def test_an_unknown_store_feature(self):
        assert "'blogs' is not a store feature" in _refused(
            declared(features=("blogs",))
        )

    @pytest.mark.parametrize(
        "name", ["SetStock", "set-stock", "_set", "s", "x" * 65, "1set"]
    )
    def test_a_name_that_is_no_tool_name(self, name):
        assert "name must match" in _refused(declared(name=name))

    def test_a_duplicate_name(self):
        assert "the name is taken" in _refused(SET_ALERT_LEVEL, declared())

    def test_an_audit_field_that_holds_text(self):
        assert "does not hold ids" in _refused(
            declared(audit_fields=("staff_note",))
        )

    def test_an_audit_field_that_holds_an_object(self):
        assert "does not hold ids" in _refused(
            declared(audit_fields=("alert_window",))
        )

    def test_an_audit_field_of_many_values_that_are_not_ids(self):
        class Texts(serializers.Serializer):
            notes = serializers.ManyRelatedField(
                child_relation=serializers.CharField()
            )

        assert "does not hold ids" in _refused(
            declared(input_serializer=Texts, audit_fields=("notes",))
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


def _read(**changes):
    """A valid read: a view permission of its read scope's own app."""
    return declared(
        **{
            "name": "read_level",
            "scope": SCOPE_STAFF_CATALOG_READ,
            "permission": "product.view_product",
            "read_only": True,
            "destructive_hint": False,
            "idempotent_hint": True,
            "audit_fields": (),
            **changes,
        }
    )


class TestReads:
    def test_a_read_is_accepted_and_marked_read_only_in_the_catalogue(self):
        entry = Registry([_read()]).catalogue().entries[0]

        assert entry["read_only_hint"] is True
        assert (
            Registry([SET_ALERT_LEVEL]).catalogue().entries[0]["read_only_hint"]
            is False
        )

    def test_a_write_scope_is_no_read_scope(self):
        assert "is a write scope" in _refused(_read(scope=TEST_SCOPE))

    def test_an_unknown_scope(self):
        assert "not a staff scope" in _refused(
            _read(scope="admin:nothing:read")
        )

    def test_a_permission_that_changes_something(self):
        assert "not a view permission" in _refused(
            _read(permission="product.change_product")
        )

    def test_a_permission_of_another_app(self):
        assert "outside the app" in _refused(
            _read(permission="order.view_order")
        )

    def test_a_read_is_never_above_tier_a(self):
        """So it can never reach the proposal branch (django#987)."""
        assert "a read is tier A" in _refused(_read(tier=Tier.B))

    @pytest.mark.parametrize(
        "hints", [{"destructive_hint": True}, {"idempotent_hint": False}]
    )
    def test_a_read_that_is_destructive_or_not_idempotent(self, hints):
        assert "not destructive and is idempotent" in _refused(_read(**hints))

    def test_a_read_records_no_ids(self):
        assert "no audit fields" in _refused(_read(audit_fields=("product",)))

    def test_a_read_still_needs_a_known_feature_and_a_tool_name(self):
        message = _refused(_read(features=("blogs",), name="Read"))

        assert "is not a store feature" in message
        assert "name must match" in message


class TestWriteScopes:
    """The scope tables agree: each write scope has an area, its own
    permission lies in it, and only ``:write`` scopes are write scopes."""

    def test_every_write_scope_has_an_area_and_no_other(self):
        writes = {s for s in STAFF_SCOPE_PERMISSIONS if s.endswith(":write")}

        assert writes == set(STAFF_WRITE_SCOPES)

    def test_each_scope_permission_lies_in_its_area(self):
        for scope, area in STAFF_WRITE_SCOPES.items():
            app_label = STAFF_SCOPE_PERMISSIONS[scope].partition(".")[0]
            assert app_label in area.app_labels, scope


@pytest.mark.django_db
def test_every_scope_names_a_permission_that_exists():
    """A typo would close the scope to every role without a word."""
    for scope, permission in STAFF_SCOPE_PERMISSIONS.items():
        if scope == TEST_SCOPE:
            continue
        app_label, codename = permission.split(".")
        assert Permission.objects.filter(
            content_type__app_label=app_label, codename=codename
        ).exists(), scope


class TestCatalogueVersion:
    def test_it_is_stable_and_short(self):
        first = Registry([SET_ALERT_LEVEL]).catalogue().version

        assert first == Registry([SET_ALERT_LEVEL]).catalogue().version
        assert len(first) == VERSION_LENGTH

    def test_it_moves_with_any_action(self):
        before = Registry([SET_ALERT_LEVEL]).catalogue().version

        assert before != Registry([declared(title="other")]).catalogue().version
        assert (
            before
            != Registry([SET_ALERT_LEVEL, declared(name="set_level_too")])
            .catalogue()
            .version
        )

    def test_each_language_has_its_own_catalogue(self):
        registry = Registry([SET_ALERT_LEVEL])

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
    assert (
        missing(
            Registry(
                [
                    SET_ALERT_LEVEL,
                    declared(name="owner", permission=OWNER_ONLY_PERMISSION),
                ]
            )
        )
        == []
    )
    assert missing(Registry([declared(permission="product.fly_product")])) == [
        "product.fly_product"
    ]
