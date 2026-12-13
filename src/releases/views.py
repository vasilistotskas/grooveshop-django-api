"""Views for ``releases``: internal sync and the editor's What's New summary."""

from __future__ import annotations

from django import urls
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django_tenants import utils as tenant_utils
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.authentication import BaseAuthentication
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from agent.staff_auth import AgentBuilderAccess
from builder.models import BuilderDocument
from builder.views.base import STAFF_AUTHENTICATION
from core.api.permissions import StoreStaffModelPermissions
from core.api.url_field import WebURLField
from core.utils.tenant_urls import get_tenant_api_base_url
from releases.sync import handle_sync_request
from releases.visibility import unread_count
from tenant.internal import (
    INTERNAL_CALLER,
    IsInternalCaller,
    is_internal_caller,
)


class ReleasesSyncTokenAuthentication(BaseAuthentication):
    """Authenticate ``PUT /api/v1/internal/releases/sync`` via ``RELEASES_SYNC_SECRET``."""

    def authenticate(self, request):
        token = request.headers.get("X-Internal-Token", "")
        if is_internal_caller(token, secret=settings.RELEASES_SYNC_SECRET):
            return AnonymousUser(), INTERNAL_CALLER
        return None


@extend_schema(exclude=True)  # ty: ignore[invalid-argument-type]
@api_view(["PUT"])
@authentication_classes([ReleasesSyncTokenAuthentication])
@permission_classes([IsInternalCaller])
@throttle_classes([])
def internal_releases_sync(request: Request) -> HttpResponse:
    """Host-routed counterpart to ``InternalRoutesMiddleware`` for the sync path."""
    with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
        return handle_sync_request(request._request)


class WhatsNewSummarySerializer(serializers.Serializer):
    unread = serializers.IntegerField(min_value=0)
    url = WebURLField()


class WhatsNewSummaryView(APIView):
    """Unread What's New count and store-admin URL for the storefront editor."""

    authentication_classes = STAFF_AUTHENTICATION
    permission_classes = [AgentBuilderAccess, StoreStaffModelPermissions]
    queryset = BuilderDocument.objects.none()

    @extend_schema(
        operation_id="getWhatsNewSummary",
        tags=["Releases"],
        responses={200: WhatsNewSummarySerializer},
        description=(
            "Unread What's New entry count for the signed-in store staff "
            "member and the absolute URL of the store admin's What's New "
            "page on the store's API host."
        ),
    )
    def get(self, request: Request) -> Response:
        payload = {
            "unread": unread_count(request),
            "url": get_tenant_api_base_url() + urls.reverse("admin:whats-new"),
        }
        return Response(WhatsNewSummarySerializer(payload).data)
