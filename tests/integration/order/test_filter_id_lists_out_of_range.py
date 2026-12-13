"""A comma-separated id list in an order or notification filter that holds a
number no id can be answers an empty page, never a database error: Django
drops an out-of-range value from an ``__in`` lookup, and a run of more than
4300 digits is the ``ValueError`` the filter turns into an empty queryset."""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("route", "param"),
    [
        ("order-list", "user_ids"),
        ("order-item-list", "order_ids"),
        ("notification-user-list", "user_ids"),
    ],
)
@pytest.mark.parametrize(
    "value",
    ["1,1" + "0" * 30, "9" * 30, "9" * 5000, "²"],
    ids=["one past a bigint", "30 digits", "5000 digits", "superscript"],
)
def test_an_id_no_row_can_have_is_an_empty_page(route, param, value):
    client = APIClient()
    client.force_authenticate(
        user=UserAccountFactory(is_staff=True, is_superuser=True)
    )

    response = client.get(reverse(route), {param: value})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["results"] == []
