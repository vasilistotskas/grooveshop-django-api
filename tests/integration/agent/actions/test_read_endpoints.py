"""``/api/v1/agent/staff/actions/<name>/read``: running a read action.

A read finds data and changes nothing: it leaves no ``AgentChange``, spends
no write budget, is never proposed, and has a route of its own so the write
route never runs one. The registry is the tests' own, patched where the
views look it up.
"""

from __future__ import annotations

import json
from typing import Any
from unittest import mock

from django.core.cache.backends.locmem import LocMemCache
from django.urls import reverse
from rest_framework import serializers, status

from agent.actions.registry import Registry
from agent.models import AgentChange
from agent.staff import SCOPE_STAFF_CATALOG_READ, STAFF_SCOPE_PERMISSIONS
from agent.throttles import StaffAgentThrottle, StaffAgentWriteThrottle
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant.enum import TenantMembershipRole
from tests.utils.agent_actions import (
    SET_ALERT_LEVEL,
    declared,
    with_test_scope,
)
from tests.utils.redis import stopped_cache
from tests.utils.staff_agent import StaffAgentTestCase
from tests.utils.store_settings import switch_store_settings


class LevelInputSerializer(serializers.Serializer):
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all())


class LevelOutputSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    low_stock_threshold = serializers.IntegerField()


def read_level(user: Any, data: dict[str, Any]) -> Product:
    return data["product"]


READ_LEVEL = declared(
    name="read_level",
    scope=SCOPE_STAFF_CATALOG_READ,
    permission="product.view_product",
    input_serializer=LevelInputSerializer,
    output_serializer=LevelOutputSerializer,
    run=read_level,
    read_only=True,
    destructive_hint=False,
    idempotent_hint=True,
    audit_fields=(),
)


class ReadEndpointTestCase(StaffAgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(with_test_scope())
        self.actions = Registry([SET_ALERT_LEVEL, READ_LEVEL])
        for module in ("agent.actions.views", "agent.staff_views"):
            self.enterContext(mock.patch(f"{module}.REGISTRY", self.actions))
        self.product = ProductFactory(
            low_stock_threshold=4, num_images=0, num_reviews=0
        )
        self.owner = self._member(TenantMembershipRole.OWNER)
        self._bearer(self.owner)

    def _read(self, name: str = READ_LEVEL.name, **body: Any):
        return self.client.post(
            reverse("agent-staff-action-read", args=[name]),
            data=json.dumps(body or {"product": self.product.pk}),
            content_type="application/json",
        )

    def _write(self, name: str, **body: Any):
        return self.client.post(
            reverse("agent-staff-action-run", args=[name]),
            data=json.dumps(body or {"product": self.product.pk, "level": 7}),
            content_type="application/json",
        )


class ReadTests(ReadEndpointTestCase):
    def test_a_read_answers_its_data_and_nothing_else(self) -> None:
        response = self._read()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "action": "read_level",
                "result": {"id": self.product.pk, "lowStockThreshold": 4},
            },
        )
        self.assertFalse(AgentChange.objects.exists())

    def test_the_catalogue_marks_it_read_only(self) -> None:
        entries = {
            entry["name"]: entry
            for entry in self.client.get(reverse("agent-staff-actions")).json()[
                "actions"
            ]
        }

        self.assertIs(entries["read_level"]["readOnlyHint"], True)
        self.assertIs(entries["set_alert_level"]["readOnlyHint"], False)
        self.assertIs(entries["read_level"]["idempotentHint"], True)
        self.assertIs(entries["read_level"]["destructiveHint"], False)

    def test_the_write_route_does_not_run_a_read(self) -> None:
        response = self._write(READ_LEVEL.name)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_action")

    def test_the_read_route_does_not_run_a_write(self) -> None:
        response = self._read(SET_ALERT_LEVEL.name, product=self.product.pk)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_action")
        self.product.refresh_from_db()
        self.assertEqual(self.product.low_stock_threshold, 4)

    def test_an_unknown_action_is_404(self) -> None:
        response = self._read("nothing_here", product=1)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["code"], "unknown_action")

    def test_invalid_input_is_the_writes_400_with_fields(self) -> None:
        response = self._read(product=0)
        write = self._write(SET_ALERT_LEVEL.name, product=0, level=1)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json(), write.json())
        self.assertIn("product", response.json()["fields"])

    def test_a_scope_not_granted_is_refused(self) -> None:
        scopes = [
            s for s in STAFF_SCOPE_PERMISSIONS if s != SCOPE_STAFF_CATALOG_READ
        ]
        self._bearer(self.owner, scopes)

        response = self._read()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "scope_not_granted")
        self.assertNotIn(
            READ_LEVEL.name,
            [
                entry["name"]
                for entry in self.client.get(
                    reverse("agent-staff-actions")
                ).json()["actions"]
            ],
        )

    def test_a_role_without_the_view_permission_is_refused(self) -> None:
        with mock.patch(
            "agent.actions.registry.role_has_permission", return_value=False
        ):
            response = self._read()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "permission_denied")

    def test_a_read_is_refused_without_a_token(self) -> None:
        self.client.credentials()

        self.assertEqual(self._read().status_code, status.HTTP_401_UNAUTHORIZED)

    def test_a_store_that_has_not_turned_ai_access_on_serves_nothing(
        self,
    ) -> None:
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=False)

        self.assertEqual(self._read().status_code, status.HTTP_404_NOT_FOUND)


class ReadBudgetTests(ReadEndpointTestCase):
    def test_a_read_spends_the_read_budget_and_never_the_write_one(
        self,
    ) -> None:
        with (
            mock.patch.object(
                StaffAgentWriteThrottle, "rate", "1/minute", create=True
            ),
            mock.patch.object(
                StaffAgentWriteThrottle, "cache", stopped_cache(), create=True
            ),
            mock.patch.object(
                StaffAgentThrottle, "rate", "2/minute", create=True
            ),
            mock.patch.object(
                StaffAgentThrottle,
                "cache",
                LocMemCache("agent-read-throttle", {}),
                create=True,
            ),
        ):
            statuses = [self._read().status_code for _ in range(3)]

        self.assertEqual(
            statuses,
            [
                status.HTTP_200_OK,
                status.HTTP_200_OK,
                status.HTTP_429_TOO_MANY_REQUESTS,
            ],
        )
