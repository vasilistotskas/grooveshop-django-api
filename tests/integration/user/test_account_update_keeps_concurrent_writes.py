"""An owner's account PATCH must not overwrite a concurrent XP award.

Regression for #932: ``BaseModelViewSet.update`` read the account row
without a lock and saved the whole instance, overwriting a loyalty
``total_xp`` increment that committed in between.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest
from django.db import connection
from django.db.models import F
from django.urls import reverse
from django_tenants.utils import schema_context
from rest_framework import status
from rest_framework.test import APIClient

from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.serializers.account import UserWriteSerializer

pytestmark = pytest.mark.django_db(transaction=True)


def test_account_patch_waits_and_keeps_concurrent_xp_award():
    user = UserAccountFactory(
        first_name="Eleni",
        total_xp=50,
        num_addresses=0,
    )

    schema = connection.schema_name
    errors: list[BaseException] = []
    blocked = False
    writer: threading.Thread | None = None

    def award_xp_concurrently() -> None:
        try:
            with schema_context(schema):
                UserAccount.objects.filter(pk=user.pk).update(
                    total_xp=F("total_xp") + 100
                )
        except BaseException as exc:
            errors.append(exc)
        finally:
            connection.close()

    original_update = UserWriteSerializer.update

    def update_with_concurrent_writer(self, instance, validated_data):
        nonlocal blocked, writer
        writer = threading.Thread(target=award_xp_concurrently)
        writer.start()
        writer.join(1.0)
        blocked = writer.is_alive()
        return original_update(self, instance, validated_data)

    client = APIClient()
    client.force_authenticate(user=user)
    url = reverse("user-account-detail", kwargs={"pk": user.pk})

    with patch.object(
        UserWriteSerializer,
        "update",
        autospec=True,
        side_effect=update_with_concurrent_writer,
    ):
        response = client.patch(url, {"first_name": "Nikos"}, format="json")

    assert writer is not None
    writer.join(20)

    assert errors == []
    assert response.status_code == status.HTTP_200_OK
    assert blocked, "concurrent XP award was not blocked by the update lock"

    user.refresh_from_db()
    assert user.first_name == "Nikos"
    assert user.total_xp == 150
