"""Bulk code generation: exact count, collisions replaced, not a scan
of every code in the table."""

from __future__ import annotations

from inspect import unwrap
from itertools import chain, repeat
from unittest.mock import patch

import pytest
from django.contrib.admin import site
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext

from promotion.admin import GenerateCodesForm, PromotionAdmin, _create_codes
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import Promotion, PromotionCode

pytestmark = pytest.mark.django_db


def test_creates_the_requested_number_with_the_prefix():
    promotion = PromotionFactory()

    created = _create_codes(
        promotion, 25, prefix="VIP-", length=8, usage_limit=1
    )

    codes = PromotionCode.objects.filter(promotion=promotion)
    assert created == 25
    assert codes.count() == 25
    assert all(code.code.startswith("VIP-") for code in codes)
    assert all(code.usage_limit == 1 for code in codes)


def test_a_taken_code_is_replaced():
    PromotionCodeFactory(code="TAKEN")
    promotion = PromotionFactory()
    values = chain(["TAKEN", "FRESH1"], repeat("FRESH2"))

    with patch(
        "promotion.admin._generate_code", side_effect=lambda *_: next(values)
    ):
        created = _create_codes(
            promotion, 2, prefix="", length=6, usage_limit=None
        )

    assert created == 2
    assert set(
        PromotionCode.objects.filter(promotion=promotion).values_list(
            "code", flat=True
        )
    ) == {"FRESH1", "FRESH2"}


def test_the_existing_codes_are_not_loaded():
    PromotionCodeFactory.create_batch(30)
    promotion = PromotionFactory()

    with CaptureQueriesContext(connection) as queries:
        _create_codes(promotion, 5, prefix="", length=10, usage_limit=None)

    for query in queries.captured_queries:
        if 'FROM "promotion_code"' in query["sql"]:
            assert " IN (" in query["sql"], query["sql"]


def test_the_dialog_creates_codes_with_the_prefix_typed_in():
    promotion = PromotionFactory()
    request = RequestFactory().post("/")
    form = GenerateCodesForm(
        request,
        promotion.pk,
        {
            "_form_submitted": "on",
            "count": 2,
            "code_prefix": " vip-",
            "length": 8,
            "usage_limit": 1,
        },
    )
    assert form.is_valid(), form.errors
    admin = PromotionAdmin(Promotion, site)
    with (
        patch.object(admin, "message_user"),
        patch("promotion.admin.reverse", return_value="/admin/"),
    ):
        unwrap(PromotionAdmin.generate_codes)(
            admin, request, form, object_id=promotion.pk
        )

    codes = PromotionCode.objects.filter(promotion=promotion)
    assert [code.code.startswith("VIP-") for code in codes] == [True, True]
