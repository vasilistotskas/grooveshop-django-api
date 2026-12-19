"""A form body whose list index is absurdly long is a coded 400, never a 500.

DRF reads ``items[0]name`` keys through ``rest_framework.utils.html.
parse_html_list``, which calls ``int()`` on the digits, and Python refuses an
integer string over 4,300 digits with a ``ValueError`` nothing maps to a client
error. ``core.api.parsers`` refuses such a key when a urlencoded body is
parsed, so every view that reads one is covered. Each case runs a real view
through the configured parsers and exception handler.
"""

from __future__ import annotations

import json
import sys
from urllib.parse import urlencode

import pytest
from django.utils import translation
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from core.api import parsers

FORM = "application/x-www-form-urlencoded"
#: Longer than Python's integer-string limit, so ``int()`` raises on it.
HUGE_INDEX = "1" * (sys.get_int_max_str_digits() + 1)


class _Row(serializers.Serializer):
    slug = serializers.CharField()


class _Body(serializers.Serializer):
    legal_documents = _Row(many=True)
    tags = serializers.ListField(child=serializers.CharField())


class _View(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []

    def post(self, request):
        body = _Body(data=request.data)
        body.is_valid(raise_exception=True)
        return Response(body.validated_data)


def _post(data: dict[str, str], *, form: bool):
    factory = APIRequestFactory()
    if form:
        request = factory.post("/x", urlencode(data), content_type=FORM)
    else:
        request = factory.post("/x", data, format="multipart")
    with translation.override("en"):
        response = _View.as_view()(request)
        response.render()
    return response, json.loads(response.content)


def test_a_huge_list_index_of_objects_is_a_coded_400():
    response, body = _post(
        {f"legalDocuments[{HUGE_INDEX}]slug": "terms", "tags[0]": "a"},
        form=True,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert body == {
        "detail": (
            f"A list index in the form body has more than "
            f"{parsers.MAX_LIST_INDEX_DIGITS} digits."
        ),
        "code": "list_index_too_long",
    }


def test_a_huge_list_index_of_values_is_a_coded_400():
    response, body = _post(
        {"legalDocuments[0]slug": "terms", f"tags[{HUGE_INDEX}]": "a"},
        form=True,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert body["code"] == "list_index_too_long"


def test_the_bound_is_the_digit_count_not_the_value():
    longest = "9" * parsers.MAX_LIST_INDEX_DIGITS
    over = "9" * (parsers.MAX_LIST_INDEX_DIGITS + 1)

    ok, _ = _post(
        {"legalDocuments[0]slug": "terms", f"tags[{longest}]": "a"}, form=True
    )
    refused, body = _post(
        {"legalDocuments[0]slug": "terms", f"tags[{over}]": "a"}, form=True
    )

    assert ok.status_code == status.HTTP_200_OK
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert body["code"] == "list_index_too_long"


@pytest.mark.parametrize("form", [True, False], ids=["form", "multipart"])
def test_a_normal_indexed_body_still_parses(form):
    response, body = _post(
        {
            "legalDocuments[0]slug": "terms",
            "legalDocuments[1]slug": "privacy",
            "tags[0]": "a",
            "tags[1]": "b",
        },
        form=form,
    )

    assert response.status_code == status.HTTP_200_OK
    assert body == {
        "legalDocuments": [{"slug": "terms"}, {"slug": "privacy"}],
        "tags": ["a", "b"],
    }


def test_a_multipart_part_cannot_name_an_index_past_the_int_limit():
    """Why only the form parser is bounded: Django refuses the part first.

    The field name sits in the part's headers, which Django caps at
    ``MAX_TOTAL_HEADER_SIZE`` (1,024 bytes), so a multipart index has fewer
    digits than the int limit and ``int()`` takes it (a client error, not a
    500).
    """
    response, body = _post(
        {"legalDocuments[0]slug": "terms", f"tags[{HUGE_INDEX}]": "a"},
        form=False,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert body["code"] == "parse_error"


def test_the_default_urlencoded_parser_is_the_bounded_one():
    urlencoded = [
        parser
        for parser in api_settings.DEFAULT_PARSER_CLASSES
        if parser.media_type == FORM
    ]

    assert urlencoded
    assert all(
        issubclass(parser, parsers.CamelCaseFormParser) for parser in urlencoded
    )
