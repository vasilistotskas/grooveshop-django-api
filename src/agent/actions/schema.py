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
- ``#/components/schemas/X`` references become ``#/$defs/X``.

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
    # Through JSON once: the lazy texts render in the active language and
    # every reference is rewritten in one pass over plain data.
    return _rewrite_refs(json.loads(json.dumps(schema, default=_text)))


def _text(value: object) -> str:
    if isinstance(value, Promise):
        return str(value)
    raise TypeError(f"{type(value).__name__} is not JSON serialisable")


def _rewrite_refs(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            key: (
                DEFS_REF_PREFIX + value.removeprefix(OPENAPI_REF_PREFIX)
                if key == "$ref" and isinstance(value, str)
                else _rewrite_refs(value)
            )
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_rewrite_refs(item) for item in node]
    return node
