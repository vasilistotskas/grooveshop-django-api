"""An action's input as JSON Schema 2020-12, the MCP tool's ``inputSchema``.

Built by drf-spectacular from the action's input serializer, as
``schema.yml`` is, so an AI app is told exactly what the serializer
accepts. This is the one module that leans on drf-spectacular beyond its
public API, and ``tests/unit/agent/actions/test_schema.py`` pins it:

- ``AutoSchema.resolve_serializer`` is the call drf-spectacular's own
  extensions use; outside a view, the inspector is given what it reads:
  a registry, a method and a view whose serializer context
  (``plumbing.build_serializer_context``) is the one an action's input
  is validated with, which holds no request.
- The camel-case hook ``schema.yml`` runs renames the properties to the
  names the request body carries.
- ``#/components/schemas/X`` references become ``#/$defs/X`` (``#`` for
  the root itself), and OpenAPI 3.0's boolean exclusive bounds become
  2020-12's numeric ones.

MCP (2026-07-28, ``Tool.inputSchema``) requires ``type: "object"`` at
the root and admits ``$ref``/``$defs``; the tests hold every action to
the first.

OpenAPI 3.0's ``nullable`` has no meaning in JSON Schema, so an action's
input declares no nullable field: an optional field is left out, never
sent as null (the tests refuse a ``nullable`` in any action's schema).
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from typing import Any

from django.utils.functional import Promise
from drf_spectacular.contrib.djangorestframework_camel_case import (
    camelize_serializer_fields,
)
from drf_spectacular.plumbing import ComponentRegistry, ResolvedComponent
from rest_framework import serializers
from rest_framework.views import APIView

from core.api.schema import AutoSchema

JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
OPENAPI_REF_PREFIX = "#/components/schemas/"
DEFS_REF_PREFIX = "#/$defs/"
#: A reference to the schema's own root (JSON Pointer ``#``).
ROOT_REF = "#"
#: OpenAPI 3.0's boolean exclusive bounds, each with the bound it flags.
EXCLUSIVE_BOUNDS = (
    ("exclusiveMinimum", "minimum"),
    ("exclusiveMaximum", "maximum"),
)
#: Where an OpenAPI component lands in its registry.
SCHEMA_COMPONENT = ResolvedComponent.SCHEMA


class _InputView(APIView):
    def get_serializer_context(self) -> dict[str, Any]:
        return {}


def input_schema(serializer: type[serializers.Serializer]) -> dict[str, Any]:
    """The JSON Schema of the request body *serializer* accepts, its
    texts in the active language."""
    inspector = AutoSchema()
    registry = ComponentRegistry()
    inspector.registry = registry
    inspector.method = "POST"
    inspector.view = _InputView()
    root = inspector.resolve_serializer(serializer, "request")
    camelize_serializer_fields(
        {"paths": {}}, SimpleNamespace(registry=registry), None, True
    )
    # An input with no fields resolves to no component at all: the shape
    # MCP recommends for a tool without parameters, accepting only {}.
    schema: dict[str, Any] = copy.deepcopy(
        root.schema or {"type": "object", "additionalProperties": False}
    )
    defs = {
        component.name: copy.deepcopy(component.schema)
        for (_, kind), component in registry._components.items()
        if kind == SCHEMA_COMPONENT and component.name != root.name
    }
    if defs:
        schema["$defs"] = defs
    schema["$schema"] = JSON_SCHEMA_DIALECT
    # Through JSON once: the lazy texts render in the active language, then
    # one pass over plain data rewrites what is OpenAPI 3.0 only.
    plain = json.loads(json.dumps(schema, default=_text))
    return _to_json_schema(plain, root.name)


def _text(value: object) -> str:
    if isinstance(value, Promise):
        return str(value)
    raise TypeError(f"{type(value).__name__} is not JSON serialisable")


def _to_json_schema(node: Any, root_name: str | None) -> Any:
    """*node* in JSON Schema 2020-12 terms.

    - ``#/components/schemas/X`` becomes ``#/$defs/X``, and a reference to
      the root itself (a serializer nesting itself) becomes ``#``.
    - OpenAPI 3.0's boolean ``exclusiveMinimum``/``exclusiveMaximum``
      (drf-spectacular's bound on a decimal's digits) become the numeric
      bound 2020-12 defines, as drf-spectacular does itself for OpenAPI
      3.1 (``plumbing.append_meta``): ``true`` takes the number from
      ``minimum``/``maximum``, ``false`` leaves the inclusive bound alone.
    """
    if isinstance(node, list):
        return [_to_json_schema(item, root_name) for item in node]
    if not isinstance(node, dict):
        return node
    converted = {
        key: _to_json_schema(value, root_name) for key, value in node.items()
    }
    ref = converted.get("$ref")
    if isinstance(ref, str) and ref.startswith(OPENAPI_REF_PREFIX):
        name = ref.removeprefix(OPENAPI_REF_PREFIX)
        converted["$ref"] = (
            ROOT_REF if name == root_name else DEFS_REF_PREFIX + name
        )
    for exclusive, inclusive in EXCLUSIVE_BOUNDS:
        flag = converted.get(exclusive)
        if isinstance(flag, bool):
            del converted[exclusive]
            if flag and inclusive in converted:
                converted[exclusive] = converted.pop(inclusive)
    return converted
