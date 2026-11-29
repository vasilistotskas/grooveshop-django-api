"""The storefront editor's sign-in: trade a ticket for a staff token, end it.

Both routes are called by the storefront's SERVER, never by a browser
(``docs/builder/sign-in-and-defaults.md``); the token goes into the storefront's own HttpOnly
cookie."""

from __future__ import annotations

from django_tenants.utils import get_public_schema_name, schema_context
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from builder import staff_session
from builder.serializers import StaffSerializer
from core.api.serializers import ErrorResponseSerializer
from core.api.throttling import StaffLoginThrottle
from tenant.api_tokens import PlatformStaffTokenAuthentication

TAGS = ["Builder"]


class StaffSessionTicketSerializer(serializers.Serializer):
    ticket = serializers.CharField(max_length=128)


class StaffSessionStaffSerializer(StaffSerializer):
    role = serializers.ChoiceField(choices=staff_session.ROLES)
    may_change_ai_profile = serializers.BooleanField(
        help_text=(
            "Whether this person may change the store's AI profile in the "
            "store admin; the editor offers that page only to them."
        )
    )


class StaffSessionInfoSerializer(serializers.Serializer):
    expires_at = serializers.DateTimeField()
    staff = StaffSessionStaffSerializer()


class StaffSessionResponseSerializer(StaffSessionInfoSerializer):
    token = serializers.CharField()


def _staff_answer(staff: staff_session.Staff) -> dict:
    return {
        "id": staff.staff_id,
        "name": staff.name,
        "role": staff.role,
        "may_change_ai_profile": staff.may_change_ai_profile,
    }


class StaffSessionView(APIView):
    """``POST``: open a session from a ticket. ``GET``: who it is.
    ``DELETE``: end it."""

    authentication_classes = [PlatformStaffTokenAuthentication]

    def get_permissions(self):
        if self.request.method == "POST":
            return [AllowAny()]
        return [IsAuthenticated()]

    def get_throttles(self):
        # Fails closed while Redis cannot count (``core.api.throttling``):
        # this spends a credential.
        return [StaffLoginThrottle()] if self.request.method == "POST" else []

    throttle_scope = "builder_session"

    @extend_schema(
        tags=TAGS,
        request=StaffSessionTicketSerializer,
        responses={
            200: StaffSessionResponseSerializer,
            400: OpenApiResponse(response=ErrorResponseSerializer),
        },
        description=(
            "Spend a single-use ticket (minted by the store admin's `Edit "
            "storefront`) for a staff token that works on the builder's "
            "routes only (`Authorization: StaffBearer <token>`), is not "
            "renewed by use and ends at `expiresAt`. Any problem with the "
            "ticket, or with the person's right to edit this store's pages "
            "now, is `400 invalid_ticket`."
        ),
    )
    def post(self, request: Request) -> Response:
        body = StaffSessionTicketSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        session = staff_session.open_session(body.validated_data["ticket"])
        return Response(
            StaffSessionResponseSerializer(
                {
                    "token": session.token,
                    "expires_at": session.expires_at,
                    "staff": _staff_answer(session.staff),
                }
            ).data
        )

    @extend_schema(
        tags=TAGS,
        responses={200: StaffSessionInfoSerializer},
        description=(
            "The person this session token belongs to, as the session's "
            "sign-in stated them, read again now: the agent gateway checks "
            "an editor's token with it before it runs the assistant."
        ),
    )
    def get(self, request: Request) -> Response:
        staff = staff_session.describe(request.user)
        if staff is None:
            raise PermissionDenied
        return Response(
            StaffSessionInfoSerializer(
                {
                    "expires_at": request.auth.expiry,
                    "staff": _staff_answer(staff),
                }
            ).data
        )

    @extend_schema(tags=TAGS, request=None, responses={204: None})
    def delete(self, request: Request) -> Response:
        with schema_context(get_public_schema_name()):
            request.auth.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
