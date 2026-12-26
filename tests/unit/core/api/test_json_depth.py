"""A JSON body nested too deeply is a coded 400, never a 500.

What walks a parsed body recurses, and a ``RecursionError`` is no
``ValueError``. ``core.api.parsers`` bounds the depth for every view, so no
view may take the library's own parser."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from django.conf import settings
from django.utils import translation
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from core.api.parsers import MAX_JSON_DEPTH
from tests.utils.json_bodies import nested_objects

DEPTH = 100_000


class _View(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []

    def post(self, request):
        return Response(request.data)


def _post(body: str):
    request = APIRequestFactory().post(
        "/x", body, content_type="application/json"
    )
    with translation.override("en"):
        response = _View.as_view()(request)
        response.render()
    return response, json.loads(response.content)


@pytest.mark.parametrize(
    "body",
    ["[" * DEPTH + "]" * DEPTH, '{"a":' * DEPTH + "1" + "}" * DEPTH],
    ids=["lists", "objects"],
)
def test_a_body_nested_without_end_is_a_coded_400(body):
    response, answer = _post(body)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert answer == {
        "detail": "The JSON body is nested too deeply.",
        "code": "json_too_deep",
    }


def test_a_body_at_the_bound_is_read():
    response, answer = _post(nested_objects(MAX_JSON_DEPTH))

    assert response.status_code == status.HTTP_200_OK
    for _level in range(MAX_JSON_DEPTH):
        answer = answer["a"]
    assert answer == 1


@pytest.mark.parametrize("depth", [MAX_JSON_DEPTH + 1, 950, 5000])
def test_a_body_past_the_bound_is_a_coded_400(depth):
    response, answer = _post(nested_objects(depth))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert answer == {
        "detail": "The JSON body is nested too deeply.",
        "code": "json_too_deep",
    }


def test_no_view_takes_the_librarys_own_json_parser():
    own = Path("core/api/parsers.py")
    assert [
        str(path.relative_to(settings.SRC_DIR))
        for path in settings.SRC_DIR.rglob("*.py")
        if path.relative_to(settings.SRC_DIR) != own
        and "camel_case.parser" in (text := path.read_text(encoding="utf-8"))
        and "CamelCaseJSONParser" in text
        and "core.api.parsers import CamelCaseJSONParser" not in text
        and "core.api.parsers.CamelCaseJSONParser" not in text
    ] == []
