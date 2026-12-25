"""The admin refuses switching on a promotion that lacks what it needs, and
saves it switched off (``promotion.activation``)."""

from __future__ import annotations

from typing import Any
from unittest import mock

import pytest
from django.contrib import admin, messages
from django.test import RequestFactory

from promotion.admin import PromotionAdmin
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import Promotion
from user.factories.account import UserAccountFactory


def _form_errors(promotion: Promotion, *, active: bool) -> dict[str, Any]:
    request = RequestFactory().get("/")
    request.user = UserAccountFactory(is_superuser=True, is_staff=True)
    model_admin = PromotionAdmin(Promotion, admin.site)
    form_class = model_admin.get_form(request, promotion, change=True)
    data = {
        "name": "Χειμώνας",
        "trigger": promotion.trigger,
        "benefit_type": promotion.benefit_type,
        "benefit_value": "10",
        "target_scope": promotion.target_scope,
        "get_discount_percent": "100",
        "priority": "0",
        "is_active": "on" if active else "",
    }
    form = form_class(data=data, instance=promotion)
    form.is_valid()
    return form.errors


@pytest.mark.django_db
def test_a_coupon_promotion_without_a_code_is_not_switched_on():
    promotion = PromotionFactory(is_active=False)

    errors = _form_errors(promotion, active=True)

    assert list(errors) == ["trigger"]


@pytest.mark.django_db
def test_the_bulk_action_leaves_an_incomplete_one_off():
    ready = PromotionFactory(is_active=False)
    PromotionCodeFactory(promotion=ready)
    lacking = PromotionFactory(is_active=False)
    model_admin = PromotionAdmin(Promotion, admin.site)

    with mock.patch.object(model_admin, "message_user") as told:
        request = RequestFactory().post("/")
        request.user = UserAccountFactory(is_superuser=True, is_staff=True)
        model_admin.activate_promotions(request, Promotion.objects.all())

    ready.refresh_from_db()
    lacking.refresh_from_db()
    assert (ready.is_active, lacking.is_active) == (True, False)
    assert [call.args[2] for call in told.call_args_list] == [
        messages.SUCCESS,
        messages.WARNING,
    ]


@pytest.mark.django_db
def test_the_same_promotion_is_saved_switched_off():
    promotion = PromotionFactory(is_active=False)

    assert _form_errors(promotion, active=False) == {}


@pytest.mark.django_db
def test_one_already_on_is_edited_though_its_code_was_switched_off():
    promotion = PromotionFactory(is_active=True)
    PromotionCodeFactory(promotion=promotion, is_active=False)

    assert _form_errors(promotion, active=True) == {}
