"""The actions a staff member's AI app may run:
``/api/v1/agent/staff/actions``.

The agent gateway lists the catalogue and offers each action as an MCP
tool on ``/mcp/admin``, then posts a call's arguments to the action. Each
action needs its scope granted on the consent page, the scope's
permission and the action's own permission on the person's role, all
read on every call. Read ``docs/agent-actions.md``.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from djangorestframework_camel_case.parser import CamelCaseJSONParser
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from agent.actions.areas import REGISTRY
from agent.actions.registry import Action
from agent.actions.run import run_action
from agent.actions.serializers import (
    StaffActionCatalogueSerializer,
    StaffActionReadResultSerializer,
    StaffActionResultSerializer,
)
from agent.staff import role_has_permission, role_permission_holds
from agent.staff_auth import granted_scopes
from agent.staff_views import StaffAgentAPIView
from agent.throttles import StaffAgentThrottle, StaffAgentWriteThrottle
from core.api.serializers import ErrorResponseSerializer
from tenant import features
from tenant.permissions import IsStaffAiAccessEnabled

_TAGS = ["Agent staff"]

UNKNOWN_ACTION = "unknown_action"
SCOPE_NOT_GRANTED = "scope_not_granted"


def _features_on(action: Action) -> bool:
    return all(features.feature_on(name) for name in action.features)


def _role_allows(user, action: Action) -> bool:
    """The role holds the scope's permission and the action's own."""
    return role_permission_holds(user, action.scope) and role_has_permission(
        user, action.permission
    )


def _checked_action(
    request: Request, view: APIView, name: str, *, read_only: bool
) -> Action:
    """The action *name*, once this request may run it as a read or a
    write (each has its own route).

    In order: an unknown action, or one of the other kind, is 404
    ``unknown_action``; a store feature it needs that is off is the
    feature's 404; a scope not granted on the consent page is 403
    ``scope_not_granted``; a role without the scope's or the action's
    permission is 403 ``permission_denied``.
    """
    action = REGISTRY.get(name)
    if action is None or action.read_only != read_only:
        raise NotFound(_("There is no such action."), code=UNKNOWN_ACTION)
    # A store feature that is off answers its own 404, logged with the
    # switch that caused it, as its other routes do.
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
    return action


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

    In order: an unknown action is 404 ``unknown_action``; a store
    feature the action needs that is off is the feature's 404; a scope not
    granted on the consent page is 403 ``scope_not_granted`` (the person
    connects again and grants it); a role without the scope's or the
    action's permission is 403 ``permission_denied``; an input the
    action refuses is 400 with ``fields``. A tier A action then applies
    and answers 200 with its result and the record of the change.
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
        action = _checked_action(request, self, name, read_only=False)
        serializer = action.input_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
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


class StaffAgentActionReadView(StaffAgentAPIView):
    """Run one read action: ``POST .../actions/<name>/read``.

    A read finds data and changes nothing: no record is written and it is
    never proposed, so it answers ``{action, result}`` and nothing else
    (the write route's ``change`` and ``state`` have no meaning here), and
    it spends the read budget only. The arguments are the tool call's JSON,
    checked by the action's input serializer exactly as a write's are, so
    a refusal has the same 400 body with ``fields``; they are posted, not
    sent as a query, because they are a nested JSON object. The refusals
    before that are the write route's, in the same order.
    """

    permission_classes = [IsStaffAiAccessEnabled, IsAuthenticated]
    parser_classes = [CamelCaseJSONParser]

    @extend_schema(
        operation_id="readAgentStaffAction",
        request=OpenApiTypes.OBJECT,
        responses={
            200: StaffActionReadResultSerializer,
            400: ErrorResponseSerializer,
            401: ErrorResponseSerializer,
            403: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
        },
        summary="Run a read action (store-admin agent surface)",
        description="The body is the action's arguments, as its "
        "inputSchema in the catalogue describes them. Only actions the "
        "catalogue marks readOnlyHint are read here.",
        tags=_TAGS,
    )
    def post(self, request: Request, name: str) -> Response:
        action = _checked_action(request, self, name, read_only=True)
        serializer = action.input_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        found = action.run(request.user, serializer.validated_data)
        return Response(
            StaffActionReadResultSerializer(
                {
                    "action": action.name,
                    "result": action.output_serializer(found).data,
                }
            ).data
        )
