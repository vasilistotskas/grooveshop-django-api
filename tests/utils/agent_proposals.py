"""The tests' own proposal setting: a store, an owner whose AI app is
connected to it, a product whose low-stock level the actions set, and the
registry of test actions patched where the views and the apply path look
it up (``tests.integration.agent.actions``).
"""

from __future__ import annotations

import json
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import APIException

from agent.actions.registry import Registry
from agent.enum import Tier
from agent.models import AgentChange
from agent.staff import STAFF_SCOPE_PERMISSIONS
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant.auth_backends import AGENT_CLIENT_ATTR, AGENT_CLIENT_ID_ATTR
from tenant.enum import TenantMembershipRole
from tests.utils.agent_actions import (
    OWNER_ONLY_PERMISSION,
    SET_ALERT_LEVEL,
    SET_ALERT_LEVEL_LIVE,
    alert_level_now,
    declared,
    with_test_scope,
)
from tests.utils.staff import stamp_platform_identity
from tests.utils.staff_agent import StaffAgentTestCase

START_LEVEL = 1
PROPOSED_LEVEL = 7
LATER_LEVEL = 3
#: Every staff scope but the tests' own, which the actions need.
OTHER_SCOPES = list(STAFF_SCOPE_PERMISSIONS)


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "The draft changed."
    default_code = "revision_conflict"


def _failing_run(user: Any, data: dict[str, Any]) -> Product:
    product = data["product"]
    product.low_stock_threshold = data["level"]
    product.save(update_fields=["low_stock_threshold"])
    raise Conflict


FAILING = declared(
    name="set_level_in_conflict",
    tier=Tier.B,
    current_state=alert_level_now,
    run=_failing_run,
)
OWNER_ONLY = declared(
    name="set_level_as_owner",
    tier=Tier.B,
    current_state=alert_level_now,
    permission=OWNER_ONLY_PERMISSION,
)
GATED = declared(
    name="set_level_when_newsletter",
    tier=Tier.B,
    current_state=alert_level_now,
    features=("newsletter",),
)


class ProposalTestCase(StaffAgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(with_test_scope())
        self.actions = Registry(
            [SET_ALERT_LEVEL, SET_ALERT_LEVEL_LIVE, FAILING, GATED, OWNER_ONLY]
        )
        for module in (
            "agent.actions.views",
            "agent.actions.proposals",
            "agent.staff_views",
        ):
            self.enterContext(mock.patch(f"{module}.REGISTRY", self.actions))
        self.product = ProductFactory.create(
            low_stock_threshold=START_LEVEL, num_images=0, num_reviews=0
        )
        self.owner = self._member(TenantMembershipRole.OWNER)
        self.token = self._bearer(self.owner)

    def _propose(
        self, name: str = SET_ALERT_LEVEL_LIVE.name, **body: Any
    ) -> Any:
        return self.client.post(
            reverse("agent-staff-action-run", args=[name]),
            data=json.dumps(
                body or {"product": self.product.pk, "level": PROPOSED_LEVEL}
            ),
            content_type="application/json",
        )

    def _proposal(
        self, name: str = SET_ALERT_LEVEL_LIVE.name, **body: Any
    ) -> AgentChange:
        """The proposal an owner's AI app made, as the endpoint records it."""
        response = self._propose(name, **body)
        self.assertEqual(
            response.status_code, status.HTTP_202_ACCEPTED, response.content
        )
        return AgentChange.objects.get(pk=response.data["change"])

    def _app_user(self) -> Any:
        """The owner as their AI app's token presents them."""
        user = type(self.owner).objects.get(pk=self.owner.pk)
        setattr(user, AGENT_CLIENT_ATTR, self.oidc_client.name)
        setattr(user, AGENT_CLIENT_ID_ATTR, self.oidc_client.id)
        return stamp_platform_identity(user)

    def _assert_admin_url(self, url: str, change: AgentChange) -> None:
        """*url* opens *change*'s page in the store's admin."""
        self.assertEqual(
            urlsplit(url).path,
            reverse("admin:agent_agentchange_change", args=[change.pk]),
        )

    def _level(self) -> int:
        self.product.refresh_from_db()
        return self.product.low_stock_threshold
