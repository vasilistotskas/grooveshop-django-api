"""``agent.actions.registry``: what a declaration must say before an AI
app is offered it."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import ImproperlyConfigured
from django.utils import translation
from parler_rest.fields import TranslatedFieldsField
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
from blog.models.post import BlogPost
from product.models.product import Product
from tests.utils.agent_actions import (
    OWNER_ONLY_PERMISSION,
    SET_ALERT_LEVEL,
    TEST_SCOPE,
    SetAlertLevelInputSerializer,
    SetAlertLevelOutputSerializer,
    alert_level_now,
    declared,
    set_alert_level,
    with_test_scope,
)


class AlertLineSerializer(serializers.Serializer):
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all())
    level = serializers.IntegerField(min_value=0)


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

    def test_an_audit_field_of_a_list_of_ids_is_accepted(self):
        class Listed(serializers.Serializer):
            products = serializers.ListField(
                child=serializers.PrimaryKeyRelatedField(
                    queryset=Product.objects.all()
                ),
                max_length=5,
            )

        Registry(
            [declared(input_serializer=Listed, audit_fields=("products",))]
        )

    @pytest.mark.parametrize("tier", [Tier.B, Tier.C])
    def test_a_proposed_tier_with_a_current_state_is_accepted(self, tier):
        Registry([declared(tier=tier, current_state=alert_level_now)])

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
        STAFF_WRITE_SCOPES[TEST_SCOPE] = WriteScope(
            frozenset({"product", "texts"}), Tier.A
        )

        assert "above the ceiling of 'admin:test:write' (A)" in _refused(
            declared(tier=Tier.B, current_state=alert_level_now)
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
    def test_a_proposed_tier_without_a_current_state(self, tier):
        """It could never be told that what it overwrites has changed."""
        assert "must declare current_state" in _refused(declared(tier=tier))

    def test_a_tier_a_action_with_a_current_state(self):
        """It applies at once, so there is nothing to compare."""
        assert "has no state to compare" in _refused(
            declared(current_state=alert_level_now)
        )

    def test_a_proposed_input_field_that_is_write_only(self):
        """A proposal keeps what the serializer represents of the input,
        which leaves a write-only field out."""

        class Secretive(SetAlertLevelInputSerializer):
            pin = serializers.CharField(write_only=True)

        message = _refused(
            declared(
                tier=Tier.B,
                current_state=alert_level_now,
                input_serializer=Secretive,
            )
        )

        assert "input field 'pin' is write-only" in message

    def test_a_write_only_field_is_fine_on_a_tier_a_action(self):
        class Secretive(SetAlertLevelInputSerializer):
            pin = serializers.CharField(write_only=True)

        Registry([declared(input_serializer=Secretive)])

    def test_a_tier_a_action_with_effects(self):
        refused = _refused(declared(effects=lambda data: []))

        assert "tier A applies at once, so nobody reads its effects" in refused

    def test_a_tier_a_action_that_publishes(self):
        refused = _refused(declared(publishes=lambda data: []))

        assert "tier A applies at once, so it may publish nothing" in refused

    def test_a_read_with_effects(self):
        refused = _refused(
            declared(
                scope=SCOPE_STAFF_CATALOG_READ,
                permission="product.view_product",
                read_only=True,
                destructive_hint=False,
                idempotent_hint=True,
                audit_fields=(),
                effects=lambda data: [],
                publishes=lambda data: [],
            )
        )

        assert "a read changes nothing, so it has no effects" in refused
        assert "a read changes nothing, so it publishes nothing" in refused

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
        assert "current_state" in message


def _proposed(
    input_serializer: type[serializers.Serializer], **changes: Any
) -> Action:
    """A tier B action taking *input_serializer*."""
    return declared(
        tier=Tier.B,
        current_state=alert_level_now,
        input_serializer=input_serializer,
        **changes,
    )


class TestProposedInput:
    """A tier B or C action's input waits in the store until a person
    decides it, then is applied: what it stores is bounded and names its
    objects by primary key, at any depth."""

    def test_bounded_input_with_primary_keys_is_accepted(self):
        class Bounded(SetAlertLevelInputSerializer):
            tags = serializers.ListField(
                child=serializers.CharField(max_length=20), max_length=5
            )
            lines = serializers.ListSerializer(
                child=AlertLineSerializer(), max_length=5
            )
            products = serializers.ListField(
                child=serializers.PrimaryKeyRelatedField(
                    queryset=Product.objects.all()
                ),
                max_length=5,
            )
            note = serializers.CharField(
                allow_null=True, required=False, default=None, max_length=20
            )

        Registry([_proposed(Bounded, audit_fields=("product", "products"))])

    def test_a_many_relation(self):
        """It takes any number of ids: a bounded list of them is the way."""

        class Many(SetAlertLevelInputSerializer):
            products = serializers.PrimaryKeyRelatedField(
                many=True, queryset=Product.objects.all()
            )

        assert "input field 'products' is a many=True relation" in _refused(
            _proposed(Many)
        )

    def test_an_optional_nullable_field_without_a_default(self):
        """Left out, it reads back as null, so what is stored is not what
        was proposed."""

        class Window(serializers.Serializer):
            note = serializers.CharField(
                allow_null=True, required=False, max_length=20
            )

        class Nullable(SetAlertLevelInputSerializer):
            note = serializers.CharField(
                allow_null=True, required=False, max_length=20
            )
            window = Window(required=False)

        message = _refused(_proposed(Nullable))

        assert "input field 'note' reads back as null when left out" in message
        assert "input field 'window.note' reads back as null" in message

    @pytest.mark.parametrize(
        ("field", "options"),
        [
            (serializers.Field, {}),
            (serializers.FileField, {}),
            (TranslatedFieldsField, {"shared_model": BlogPost}),
        ],
    )
    def test_a_field_of_a_type_nothing_checks(self, field, options):
        # Named as parler-rest needs it: its field finds its model's
        # translations by the name it is bound to.
        class Unchecked(AlertLineSerializer):
            translations = field(required=False, **options)

        refused = _refused(
            declared(
                tier=Tier.B,
                input_serializer=Unchecked,
                current_state=alert_level_now,
            )
        )

        assert (
            f"input field 'translations' is a {field.__name__}, which nothing here "
            "can check"
        ) in refused

    def test_text_without_a_max_length(self):
        class Unbounded(SetAlertLevelInputSerializer):
            reply = serializers.CharField()

        assert "input field 'reply' has no max_length" in _refused(
            _proposed(Unbounded)
        )

    def test_a_read_only_field(self):
        """It takes no input, yet its representation would be stored with
        the proposal, unchecked."""

        class Annotated(SetAlertLevelInputSerializer):
            summary = serializers.SerializerMethodField()
            label = serializers.CharField(read_only=True)

            def get_summary(self, data: dict[str, Any]) -> dict[str, Any]:
                return {"note": "x" * 10_000}

        message = _refused(_proposed(Annotated))

        assert "input field 'summary' is read-only" in message
        assert "input field 'label' is read-only" in message

    def test_a_read_only_field_is_fine_on_a_tier_a_action(self):
        class Annotated(SetAlertLevelInputSerializer):
            label = serializers.CharField(read_only=True)

        Registry([declared(input_serializer=Annotated)])

    def test_a_list_whose_items_nothing_checks(self):
        """A ListField without a child takes any value as an item: a
        mapping, or text of any length, inside the bounded list."""

        class Untyped(SetAlertLevelInputSerializer):
            tags = serializers.ListField(max_length=5)

        assert "input field 'tags[]' is checked by no field" in _refused(
            _proposed(Untyped)
        )

    def test_a_list_without_a_max_length(self):
        class Unbounded(SetAlertLevelInputSerializer):
            tags = serializers.ListField(
                child=serializers.CharField(max_length=20)
            )

        assert "input field 'tags' has no max_length" in _refused(
            _proposed(Unbounded)
        )

    def test_unbounded_text_inside_a_list(self):
        class Unbounded(SetAlertLevelInputSerializer):
            tags = serializers.ListField(
                child=serializers.CharField(), max_length=5
            )

        assert "input field 'tags[]' has no max_length" in _refused(
            _proposed(Unbounded)
        )

    def test_a_list_of_nested_inputs_without_a_max_length(self):
        class Unbounded(SetAlertLevelInputSerializer):
            lines = serializers.ListSerializer(child=AlertLineSerializer())

        assert "input field 'lines' has no max_length" in _refused(
            _proposed(Unbounded)
        )

    def test_unbounded_text_in_a_nested_input(self):
        class Window(serializers.Serializer):
            note = serializers.CharField()

        class Unbounded(SetAlertLevelInputSerializer):
            window = Window()

        assert "input field 'window.note' has no max_length" in _refused(
            _proposed(Unbounded)
        )

    @pytest.mark.parametrize(
        "field", [serializers.DictField, serializers.JSONField]
    )
    def test_a_mapping(self, field):
        class Unbounded(SetAlertLevelInputSerializer):
            extra = field()

        assert "input field 'extra' takes a mapping of any size" in _refused(
            _proposed(Unbounded)
        )

    def test_a_relation_found_by_slug(self):
        class BySlug(SetAlertLevelInputSerializer):
            product = serializers.SlugRelatedField(
                slug_field="sku", queryset=Product.objects.all()
            )

        assert (
            "input field 'product' finds its object by something other than "
            "its primary key"
        ) in _refused(_proposed(BySlug))

    def test_a_relation_found_by_url(self):
        class ByUrl(SetAlertLevelInputSerializer):
            product = serializers.HyperlinkedRelatedField(
                view_name="product-detail", queryset=Product.objects.all()
            )

        assert "'product' finds its object by something other" in _refused(
            _proposed(ByUrl)
        )

    def test_a_list_of_relations_found_by_slug(self):
        class BySlug(SetAlertLevelInputSerializer):
            products = serializers.ListField(
                child=serializers.SlugRelatedField(
                    slug_field="sku", queryset=Product.objects.all()
                ),
                max_length=5,
            )

        assert "'products[]' finds its object by something other" in _refused(
            _proposed(BySlug)
        )

    def test_a_tier_a_action_applies_at_once_and_stores_nothing(self):
        class Free(SetAlertLevelInputSerializer):
            reply = serializers.CharField()
            extra = serializers.JSONField()
            by_sku = serializers.SlugRelatedField(
                slug_field="sku", queryset=Product.objects.all()
            )

        Registry([declared(input_serializer=Free)])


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
        """So it is never proposed (``agent.actions.proposals``)."""
        assert "a read is tier A" in _refused(_read(tier=Tier.B))

    @pytest.mark.parametrize(
        "hints", [{"destructive_hint": True}, {"idempotent_hint": False}]
    )
    def test_a_read_that_is_destructive_or_not_idempotent(self, hints):
        assert "not destructive and is idempotent" in _refused(_read(**hints))

    def test_a_read_records_no_ids(self):
        assert "no audit fields" in _refused(_read(audit_fields=("product",)))

    def test_a_read_declares_no_current_state(self):
        assert "has no current_state" in _refused(
            _read(current_state=alert_level_now)
        )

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
