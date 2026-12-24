"""One-time ticket minting for WebSocket authentication.

The client fetches a short-lived ticket via authenticated HTTP, then
passes it as `?ticket=<value>` in the WebSocket URL. The consumer
middleware consumes the ticket once (single-use) to authenticate the
connection.

Why tickets instead of passing the Knox token directly as a URL param:
- Proxies, CDNs, and browser history log URL query strings in plaintext.
- Knox tokens live for 7 days — logged tokens are long-lived credentials.
- Tickets expire in 60s and delete on first use, so intercepted values
  lose usefulness almost immediately.
"""

from __future__ import annotations

import logging

from drf_spectacular.utils import extend_schema, inline_serializer
from knox.models import get_token_model
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from core import tickets

logger = logging.getLogger(__name__)

WS_TICKET_TTL_SECONDS = 60


# `@extend_schema` over `@api_view` is drf-spectacular's own documented
# pattern (see its FAQ). The suppressions on the decorators below are a ty
# limitation, not a defect here: `djangorestframework-stubs` declares
# `AsView` as `Protocol[_View]` with `__call__: _View` — an attribute
# annotated with the class's own TypeVar — and ty will not resolve that
# into callability when checking `TypeVar F, bound=Callable[..., Any]`.
# Reduced to 25 lines with no Django involved: the same Protocol with a
# concrete `__call__: Callable[..., Any]` passes, the generic form fails.
# Upstream master still declares it the same way, so a stubs bump does
# not help. Suppressed per line rather than per file so real
# argument-type errors in these modules are still reported.
@extend_schema(  # ty: ignore[invalid-argument-type]
    operation_id="createWebSocketTicket",
    summary="Mint a short-lived WebSocket ticket",
    description=(
        "Returns a single-use ticket valid for 60 seconds. Pass as "
        "`?ticket=<value>` on the WebSocket connection URL."
    ),
    tags=["WebSocket"],
    request=None,
    responses={
        200: inline_serializer(
            name="WebSocketTicketResponse",
            fields={
                "ticket": serializers.CharField(),
                "expires_in": serializers.IntegerField(),
            },
        )
    },
    methods=["POST"],
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_websocket_ticket(request):
    # The ticket names the login that asks for it, so only a customer's API
    # token gets one (a staff token's user is a platform identity, whose id is
    # not a customer's), and only while it exists: a concurrent password
    # change may have revoked it since the request was authenticated.
    login = request.auth
    if (
        not isinstance(login, get_token_model())
        or not get_token_model().objects.filter(digest=login.digest).exists()
    ):
        logger.warning(
            "WS ticket denied: no live customer login, user %s",
            request.user.pk,
        )
        return Response(
            {"detail": "No active session.", "code": "session_required"},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    ticket = tickets.mint(
        tickets.WEBSOCKET, login.digest, WS_TICKET_TTL_SECONDS
    )
    return Response(
        {"ticket": ticket, "expires_in": WS_TICKET_TTL_SECONDS},
        status=status.HTTP_200_OK,
    )
