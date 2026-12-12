"""The builder's refused-parameter 400 declares the ``param`` it carries.

``BuilderError`` puts the refused parameter's name in the body next to
``detail`` and ``code``. A client generated from ``schema.yml`` reads only
what the 400 declares, so each operation that raises such an error points at
``BuilderParamError`` (#960).
"""

from __future__ import annotations

import pytest
from django.urls import reverse

REFUSING_OPERATIONS = [
    pytest.param("builder:document-list", id="documents"),
    pytest.param("builder:brain-search", id="brain-search"),
    pytest.param("builder:brain-reviews", id="brain-reviews"),
    pytest.param("builder:link-targets", id="link-targets"),
    pytest.param("builder:link-search", id="link-search"),
    pytest.param("builder:link-labels", id="link-labels"),
]


def _refs(node: dict) -> list[str]:
    options = node.get("anyOf") or node.get("oneOf") or [node]
    return [option["$ref"].rsplit("/", 1)[-1] for option in options]


@pytest.mark.parametrize("route", REFUSING_OPERATIONS)
def test_an_operation_that_refuses_a_parameter_declares_its_param(
    openapi_schema, route
):
    operation = openapi_schema["paths"][reverse(route)]["get"]

    declared = operation["responses"]["400"]["content"]["application/json"][
        "schema"
    ]

    assert "BuilderParamError" in _refs(declared)


def test_param_is_an_optional_string_beside_detail_and_code(openapi_schema):
    component = openapi_schema["components"]["schemas"]["BuilderParamError"]

    assert component["properties"]["param"]["type"] == "string"
    assert set(component["properties"]) == {"detail", "code", "param"}
    assert component["required"] == ["detail"]
