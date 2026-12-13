"""The actions a staff member's AI app may run:
``/api/v1/agent/staff/actions``.

The agent gateway lists the catalogue and offers each action as an MCP
tool on ``/mcp/admin``, then posts a call's arguments to the action. Each
action needs its scope granted on the consent page, the scope's
permission and the action's own permission on the person's role, all
read on every call. A tier B or C action is proposed, not run: the person
confirms it in their own signed-in admin, on the page of the change, and
the AI app reads how it ended (``StaffAgentProposalView``). Read
``docs/agent-actions.md``.
"""

from __future__ import annotations

from uuid import UUID

from django import urls
from django.utils.translation import gettext_lazy as _
from djangorestframework_camel_case.parser import CamelCaseJSONParser
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from agent.actions import proposals
from agent.actions.registry import (
    REGISTRY,
    UNKNOWN_ACTION,
    Action,
    role_allows,
)
from agent.actions.run import run_action
from agent.actions.serializers import (
    StaffActionCatalogueSerializer,
    StaffActionProposalSerializer,
    StaffActionResultSerializer,
    StaffProposalSerializer,
)
from agent.enum import Tier
from agent.models import AgentChange
from agent.staff_auth import SCOPE_NOT_GRANTED, granted_scopes
from agent.staff_views import StaffAgentAPIView
from agent.throttles import StaffAgentThrottle, StaffAgentWriteThrottle
from core.api.serializers import ErrorResponseSerializer
from core.utils.tenant_urls import get_tenant_api_base_url
from tenant import features
from tenant.permissions import IsStaffAiAccessEnabled
from tenant.staff_actors import agent_client_id, staff_id

_TAGS = ["Agent staff"]

UNKNOWN_PROPOSAL = "unknown_proposal"


def _open_to(view: StaffAgentAPIView, request: Request, action: Action):
    """Refuse unless this AI app may use *action* for its person, now.

    A store feature the action needs that is off answers its own 404,
    logged with the switch that caused it, as its other routes do; a
    scope not granted on the consent page is 403 ``scope_not_granted``
    (the person connects again and grants it); a role without the scope's
    or the action's permission is 403 ``permission_denied``.
    """
    for feature in action.features:
        for gate in features.feature_gates(feature):
            if not gate().has_permission(request, view):
                raise NotFound()
    if action.scope not in granted_scopes(request):
        raise PermissionDenied(
            _(
                "This AI app was not allowed this when it was "
                "connected. Connect it again and allow it."
            ),
            code=SCOPE_NOT_GRANTED,
        )
    if not role_allows(request.user, action):
        raise PermissionDenied(
            _("Your role in this store does not allow this action.")
        )


def _admin_url(change: AgentChange) -> str:
    """Where a person approves the proposal, in the store's admin."""
    return get_tenant_api_base_url() + urls.reverse(
        "admin:agent_agentchange_change", args=[change.pk]
    )


class StaffAgentActionsView(StaffAgentAPIView):
    """The actions this AI app may run for its person, now.

    Open to any valid staff token: the list itself is what the token's
    scopes and the person's role allow, so it can be empty.
    """

    permission_classes = [IsStaffAiAccessEnabled, IsAuthenticated]

    @extend_schema(
        operation_id="listAgentStaffActions",
        responses={
            200: StaffActionCatalogueSerializer,
            401: ErrorResponseSerializer,
            403: ErrorResponseSerializer,
        },
        summary="Actions an AI app may run (store-admin agent surface)",
        tags=_TAGS,
    )
    def get(self, request: Request) -> Response:
        catalogue = REGISTRY.catalogue()
        granted = granted_scopes(request)
        usable = {
            action.name
            for action in REGISTRY
            if action.scope in granted
            and proposals.features_on(action)
            and role_allows(request.user, action)
        }
        return Response(
            StaffActionCatalogueSerializer(
                {
                    "version": catalogue.version,
                    "actions": [
                        entry
                        for entry in catalogue.entries
                        if entry["name"] in usable
                    ],
                }
            ).data
        )


class StaffAgentActionRunView(StaffAgentAPIView):
    """Run one action with the AI app's arguments.

    In order: an unknown action is 404 ``unknown_action``; then the
    refusals of ``_open_to``; an input the action refuses is 400 with
    ``fields``. A tier A action then applies and answers 200 with its
    result and the record of the change. A tier B or C action is only
    proposed: 202 with the proposal and ``adminUrl``, where the person
    approves it in their own signed-in admin (``StaffAgentProposalView``
    reads how it ended), or 409 ``too_many_proposals`` while the app
    already has ``STAFF_AGENT_WAITING_PROPOSALS_LIMIT`` waiting for its
    person in this store.
    """

    permission_classes = [IsStaffAiAccessEnabled, IsAuthenticated]
    throttle_classes = [StaffAgentThrottle, StaffAgentWriteThrottle]
    # Arguments are a tool call's JSON, nested objects included.
    parser_classes = [CamelCaseJSONParser]

    @extend_schema(
        operation_id="runAgentStaffAction",
        request=OpenApiTypes.OBJECT,
        responses={
            200: StaffActionResultSerializer,
            202: StaffActionProposalSerializer,
            400: ErrorResponseSerializer,
            401: ErrorResponseSerializer,
            403: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            409: ErrorResponseSerializer,
        },
        summary="Run an action (store-admin agent surface)",
        description="The body is the action's arguments, as its "
        "inputSchema in the catalogue describes them. A proposed action "
        "is refused with 409 too_many_proposals while the AI app already "
        "has as many proposals waiting for its person as it may.",
        tags=_TAGS,
    )
    def post(self, request: Request, name: str) -> Response:
        action = REGISTRY.get(name)
        if action is None:
            raise NotFound(_("There is no such action."), code=UNKNOWN_ACTION)
        _open_to(self, request, action)
        serializer = action.input_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if action.tier != Tier.A:
            change = proposals.propose(request.user, action, serializer)
            return Response(
                StaffActionProposalSerializer(
                    {
                        "action": action.name,
                        "tier": action.tier,
                        "state": change.state,
                        "change": change.pk,
                        "expires_at": change.expires_at,
                        "admin_url": _admin_url(change),
                    }
                ).data,
                status=status.HTTP_202_ACCEPTED,
            )
        change, target = run_action(
            request.user, action, serializer.validated_data
        )
        return Response(
            StaffActionResultSerializer(
                {
                    "action": action.name,
                    "tier": action.tier,
                    "state": change.state,
                    "change": change.pk,
                    "result": action.output_serializer(target).data,
                }
            ).data
        )


class StaffAgentProposalView(StaffAgentAPIView):
    """How a proposal stands: waiting, applied, declined or expired.

    Read-only. Only the staff member whose AI app made the proposal,
    through that same app, finds it (404 ``unknown_proposal`` for any
    other, and in any other store). A waiting proposal past its time is
    reported expired. The AI app cannot decide it: the person does, in
    their own signed-in admin, at ``adminUrl``.
    """

    permission_classes = [IsStaffAiAccessEnabled, IsAuthenticated]

    @extend_schema(
        operation_id="getAgentStaffProposal",
        responses={
            200: StaffProposalSerializer,
            401: ErrorResponseSerializer,
            403: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
        },
        summary="How a proposed change stands (store-admin agent surface)",
        tags=_TAGS,
    )
    def get(self, request: Request, pk: UUID) -> Response:
        # A tier A change is a record, never a proposal.
        change = AgentChange.objects.filter(
            pk=pk,
            tier__in=(Tier.B, Tier.C),
            staff_id=staff_id(request.user),
            agent_client_id=agent_client_id(request.user),
        ).first()
        if change is None:
            raise NotFound(
                _("There is no such proposal."), code=UNKNOWN_PROPOSAL
            )
        state, decided_at = proposals.proposal_status(change)
        return Response(
            StaffProposalSerializer(
                {
                    "action": change.action,
                    "tier": change.tier,
                    "state": state,
                    "change": change.pk,
                    "expires_at": change.expires_at,
                    "decided_at": decided_at,
                    "admin_url": _admin_url(change),
                }
            ).data
        )
