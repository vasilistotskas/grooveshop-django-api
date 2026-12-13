"""What every staff route has in common: the renderer, parser and
permission, the ``If-Match`` revision and the ``ETag`` of a document.
"""

from __future__ import annotations

from typing import Any

from django.db.models import QuerySet
from django.utils.translation import gettext as _
from rest_framework.generics import ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.views import APIView

from agent.staff_auth import AgentBuilderAccess, StaffAgentTokenAuthentication
from builder.errors import (
    BuilderError,
    PreconditionRequired,
)
from builder.models import (
    BuilderDocument,
)
from builder.rendering import (
    BuilderJSONParser,
    BuilderJSONRenderer,
)
from core.api.permissions import StoreStaffModelPermissions
from core.utils.ids import parse_count


def expected_revision(request: Request) -> int:
    """The revision named in ``If-Match`` (``"3"``, ``W/"3"`` or ``3``)."""
    raw = request.headers.get("If-Match")
    if raw is None:
        raise PreconditionRequired()
    value = raw.strip().removeprefix("W/").strip('"')
    revision = parse_count(value)
    if revision is None:
        raise BuilderError(
            _("If-Match must be a revision number."), code="invalid_revision"
        )
    return revision


def etagged(response: Response, revision: int) -> Response:
    response["ETag"] = f'"{revision}"'
    return response


#: A person's credentials, and an AI app's staff token first: the
#: customer token authentication claims every ``Bearer`` and refuses one
#: it does not know, and the agent's returns None for anything that is
#: not its own. A view that sets its own permissions keeps
#: ``AgentBuilderAccess`` first, so an AI app is held to its scope and
#: switch everywhere.
STAFF_AUTHENTICATION = [
    StaffAgentTokenAuthentication,
    *api_settings.DEFAULT_AUTHENTICATION_CLASSES,
]


class StaffView(APIView):
    """Common to every staff route."""

    renderer_classes = [BuilderJSONRenderer]
    parser_classes = [BuilderJSONParser]
    authentication_classes = STAFF_AUTHENTICATION
    permission_classes = [AgentBuilderAccess, StoreStaffModelPermissions]
    queryset: QuerySet[Any] = BuilderDocument.objects.none()


class StaffListView(ListAPIView):
    renderer_classes = [BuilderJSONRenderer]
    parser_classes = [BuilderJSONParser]
    authentication_classes = STAFF_AUTHENTICATION
    permission_classes = [AgentBuilderAccess, StoreStaffModelPermissions]
