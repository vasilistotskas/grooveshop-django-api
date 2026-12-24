"""The base of the tests that run the production actions
(``agent.actions.areas``) through the endpoints: a store's owner, their AI
app, and the person who approves what it proposes.
"""

from __future__ import annotations

import json
from typing import Any

from django.urls import reverse
from rest_framework import status

from agent.models import AgentChange
from tenant.enum import TenantMembershipRole
from tests.utils.staff import stamp_platform_identity
from tests.utils.staff_agent import StaffAgentTestCase


class RealActionsTestCase(StaffAgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.owner = self._member(TenantMembershipRole.OWNER)
        self._bearer(self.owner)
        self.approver = stamp_platform_identity(self.owner)

    def _run(self, name: str, body: dict[str, Any]) -> Any:
        return self.client.post(
            reverse("agent-staff-action-run", args=[name]),
            data=json.dumps(body),
            content_type="application/json",
        )

    def _applied(self, name: str, body: dict[str, Any]) -> Any:
        """A tier A action's result."""
        response = self._run(name, body)
        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )
        return response.json()["result"]

    def _proposal(self, name: str, body: dict[str, Any]) -> AgentChange:
        response = self._run(name, body)
        self.assertEqual(
            response.status_code, status.HTTP_202_ACCEPTED, response.content
        )
        return AgentChange.objects.get(pk=response.data["change"])
