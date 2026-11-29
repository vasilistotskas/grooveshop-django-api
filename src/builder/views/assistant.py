"""The editor's AI assistant in this store (staff route)."""

from __future__ import annotations

from drf_spectacular.utils import extend_schema
from rest_framework.request import Request
from rest_framework.response import Response

from builder.assistant import assistant_state
from builder.schema import NOT_FOUND, TAGS
from builder.serializers import AssistantStateSerializer
from builder.views.base import StaffView


class AssistantView(StaffView):
    """Whether the assistant can run, where this person sets it up, and the
    month's AI budget."""

    @extend_schema(
        tags=TAGS,
        responses={200: AssistantStateSerializer, **NOT_FOUND},
        description=(
            "`available`: the store has an AI profile. `settingsUrl`: the "
            "store admin page of the AI profile and budget, only for a person "
            "who may change the store's own settings (Admin, Owner); null "
            "otherwise. `budget`: whether this month's AI budget is used up, "
            "and when it renews. The agent gateway checks both again on every "
            "ask."
        ),
    )
    def get(self, request: Request) -> Response:
        return Response(
            AssistantStateSerializer(assistant_state(request.user)).data
        )
