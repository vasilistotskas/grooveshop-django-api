"""The actions a staff member's AI app may run:
``/api/v1/agent/staff/actions``.

The agent gateway lists the catalogue and offers each action as an MCP
tool on ``/mcp/admin``, then posts a call's arguments to the action. Each
action needs its scope granted on the consent page, the scope's
permission and the action's own permission on the person's role, all
read on every call. A tier B or C action is proposed, not run: a person
confirms it in the chat (``StaffAgentProposalConfirmView``) or in the
admin list of AI changes. Read ``docs/agent-actions.md``.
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
from agent.actions.registry import REGISTRY, UNKNOWN_ACTION, Action
from agent.actions.run import run_action
from agent.actions.serializers import (
    StaffActionCatalogueSerializer,
    StaffActionProposalSerializer,
    StaffActionResultSerializer,
)
from agent.enum import Tier
from agent.models import AgentChange
from agent.staff import role_has_permission, role_permission_holds
from agent.staff_auth import granted_scopes
from agent.staff_views import StaffAgentAPIView
from agent.throttles import StaffAgentThrottle, StaffAgentWriteThrottle
from core.api.serializers import ErrorResponseSerializer
from core.utils.tenant_urls import get_tenant_api_base_url
from tenant import features
from tenant.permissions import IsStaffAiAccessEnabled
from tenant.staff_actors import agent_client_id, staff_id

_TAGS = ["Agent staff"]

SCOPE_NOT_GRANTED = "scope_not_granted"
UNKNOWN_PROPOSAL = "unknown_proposal"


def _features_on(action: Action) -> bool:
    return all(features.feature_on(name) for name in action.features)


def _role_allows(user, action: Action) -> bool:
    """The role holds the scope's permission and the action's own."""
    return role_permission_holds(user, action.scope) and role_has_permission(
        user, action.permission
    )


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
    if not _role_allows(request.user, action):
        raise PermissionDenied(
            _("Your role in this store does not allow this action.")
        )


def _admin_url(change: AgentChange) -> str:
    """Where a person approves the proposal, in the store's admin."""
    return get_tenant_api_base_url() + urls.reverse(
        "admin:agent_agentchange_change", args=[change.pk]
    )


def _result(change: AgentChange, action: Action, target) -> Response:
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
            and _features_on(action)
            and _role_allows(request.user, action)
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
    proposed: 202 with the proposal, which a person confirms
    (``StaffAgentProposalConfirmView``) or approves in the admin.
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
        },
        summary="Run an action (store-admin agent surface)",
        description="The body is the action's arguments, as its "
        "inputSchema in the catalogue describes them.",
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
        return _result(change, action, target)


class StaffAgentProposalConfirmView(StaffAgentAPIView):
    """Confirm a proposal the AI app made, for the person it acted for.

    The gateway calls this after the person said yes in the chat. Only the
    staff member whose AI app made the proposal, through that same app,
    finds it (404 ``unknown_proposal`` for any other, in any store). Then,
    inside one transaction (``agent.actions.proposals.apply``): a proposal
    already decided or expired is 409 (``proposal_applied``,
    ``proposal_declined``, ``proposal_expired``); the refusals of
    ``_open_to`` are read again now, so a scope or a role lost since is
    403; the input is validated again (400); a state that changed since
    the proposal is 409 ``proposal_stale`` and nothing is overwritten;
    the service's own errors pass through. It answers 200 with the result,
    as a tier A run does.
    """

    permission_classes = [IsStaffAiAccessEnabled, IsAuthenticated]
    throttle_classes = [StaffAgentThrottle, StaffAgentWriteThrottle]

    @extend_schema(
        operation_id="confirmAgentStaffProposal",
        request=None,
        responses={
            200: StaffActionResultSerializer,
            400: ErrorResponseSerializer,
            401: ErrorResponseSerializer,
            403: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            409: ErrorResponseSerializer,
        },
        summary="Confirm a proposed change (store-admin agent surface)",
        tags=_TAGS,
    )
    def post(self, request: Request, pk: UUID) -> Response:
        change = AgentChange.objects.filter(
            pk=pk,
            staff_id=staff_id(request.user),
            agent_client_id=agent_client_id(request.user),
        ).first()
        if change is None:
            raise NotFound(
                _("There is no such proposal."), code=UNKNOWN_PROPOSAL
            )
        change, action, target = proposals.apply(
            change.pk,
            request.user,
            authorize=lambda action: _open_to(self, request, action),
        )
        return _result(change, action, target)
