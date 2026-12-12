"""``agent.actions.schema``: an action's input as the JSON Schema an MCP
client validates a tool call with.

This pins the drf-spectacular internals the module leans on: a bump that
changes them fails here, not in an AI app.
"""

from __future__ import annotations

import json

import pytest
from django.utils import translation
from jsonschema import Draft202012Validator
from rest_framework import serializers

from agent.actions.registry import REGISTRY
from agent.actions.schema import DEFS_REF_PREFIX, ROOT_REF, input_schema
from tests.utils.agent_actions import (
    NOTE_MAX_LENGTH,
    SET_ALERT_LEVEL,
    SetAlertLevelInputSerializer,
)


def _refs(node) -> list[str]:
    if isinstance(node, dict):
        return [
            *([node["$ref"]] if "$ref" in node else []),
            *(ref for value in node.values() for ref in _refs(value)),
        ]
    if isinstance(node, list):
        return [ref for item in node for ref in _refs(item)]
    return []


def _assert_usable(schema: dict) -> None:
    """What every action's schema must be, whatever its input."""
    Draft202012Validator.check_schema(schema)
    # Tool arguments are always an object (MCP ``Tool.inputSchema``).
    assert schema["type"] == "object"
    text = json.dumps(schema)
    assert "nullable" not in text
    assert "#/components/" not in text
    for ref in _refs(schema):
        if ref == ROOT_REF:  # a serializer nesting itself
            continue
        assert ref.startswith(DEFS_REF_PREFIX)
        assert ref.removeprefix(DEFS_REF_PREFIX) in schema["$defs"]


@pytest.fixture
def schema():
    return input_schema(SetAlertLevelInputSerializer)


def test_it_is_a_2020_12_schema_with_nothing_unresolved(schema):
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    _assert_usable(schema)


def test_properties_carry_the_request_body_names(schema):
    assert set(schema["properties"]) == {
        "product",
        "level",
        "staffNote",
        "alertWindow",
    }
    assert sorted(schema["required"]) == ["level", "product"]
    window = schema["$defs"]["AlertWindowRequest"]
    assert set(window["properties"]) == {"startsAt", "reasonCode"}
    assert schema["properties"]["alertWindow"] == {
        "$ref": "#/$defs/AlertWindowRequest"
    }


def test_the_serializer_bounds_are_published(schema):
    assert schema["properties"]["level"]["minimum"] == 0
    assert schema["properties"]["staffNote"]["maxLength"] == NOTE_MAX_LENGTH
    reason = schema["$defs"]["AlertWindowRequest"]["properties"]["reasonCode"]
    assert reason["enum"] == ["season", "promotion"]


def test_a_valid_call_passes_the_schema_and_an_invalid_one_does_not(schema):
    validator = Draft202012Validator(schema)
    call = {
        "product": 1,
        "level": 4,
        "alertWindow": {
            "startsAt": "2026-12-12T10:00:00Z",
            "reasonCode": "season",
        },
    }

    assert list(validator.iter_errors(call)) == []
    assert list(validator.iter_errors({**call, "level": -1}))
    assert list(validator.iter_errors({"product": 1}))
    assert list(
        validator.iter_errors(
            {**call, "alertWindow": {"startsAt": "x", "reasonCode": "gift"}}
        )
    )


def test_texts_render_in_the_active_language():
    class Labelled(serializers.Serializer):
        quantity = serializers.IntegerField(
            help_text=translation.gettext_lazy("Quantity")
        )

    with translation.override("el"):
        greek = input_schema(Labelled)
    with translation.override("en"):
        english = input_schema(Labelled)

    assert english["properties"]["quantity"]["description"] == "Quantity"
    assert greek["properties"]["quantity"]["description"] == "Ποσότητα"


def test_an_input_with_no_fields_is_an_empty_object():
    class Nothing(serializers.Serializer):
        pass

    schema = input_schema(Nothing)

    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert "properties" not in schema
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    assert list(validator.iter_errors({})) == []
    assert list(validator.iter_errors({"anything": 1}))


def test_a_nullable_field_is_caught():
    """The rule ``_assert_usable`` holds every action to."""

    class Nullable(serializers.Serializer):
        note = serializers.CharField(allow_null=True)

    with pytest.raises(AssertionError):
        _assert_usable(input_schema(Nullable))


@pytest.mark.parametrize(
    "action", [*REGISTRY, SET_ALERT_LEVEL], ids=lambda action: action.name
)
def test_every_action_has_a_usable_schema(action):
    for language in ("el", "en"):
        with translation.override(language):
            _assert_usable(input_schema(action.input_serializer))


def test_a_decimal_bound_is_a_2020_12_exclusive_number():
    """drf-spectacular writes a decimal's digit limit as OpenAPI 3.0's
    boolean ``exclusiveMaximum``; 2020-12 wants the number itself."""

    class Priced(serializers.Serializer):
        price = serializers.DecimalField(
            max_digits=4, decimal_places=2, coerce_to_string=False
        )
        discount = serializers.DecimalField(
            max_digits=4, decimal_places=2, min_value=0, max_value=50
        )

    schema = input_schema(Priced)

    _assert_usable(schema)
    price = schema["properties"]["price"]
    assert price["exclusiveMaximum"] == 100
    assert price["exclusiveMinimum"] == -100
    assert "maximum" not in price
    assert "minimum" not in price
    validator = Draft202012Validator(schema)
    assert not list(validator.iter_errors({"price": 99.99, "discount": 0}))
    assert list(validator.iter_errors({"price": 100, "discount": 0}))
    # Inclusive bounds stay inclusive.
    discount = schema["properties"]["discount"]
    assert (discount["minimum"], discount["maximum"]) == (0, 50)
    assert not list(validator.iter_errors({"price": 1, "discount": 50}))


def test_a_serializer_that_nests_itself_resolves():
    class Tree(serializers.Serializer):
        name = serializers.CharField()

        def get_fields(self):
            fields = super().get_fields()
            fields["children"] = Tree(many=True, required=False)
            return fields

    schema = input_schema(Tree)

    _assert_usable(schema)
    assert schema["properties"]["children"]["items"] == {"$ref": ROOT_REF}
    validator = Draft202012Validator(schema)
    assert not list(
        validator.iter_errors(
            {"name": "a", "children": [{"name": "b", "children": []}]}
        )
    )
    assert list(validator.iter_errors({"name": "a", "children": [{}]}))
