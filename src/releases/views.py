"""Internal sync endpoint for ``releases`` (excluded from OpenAPI schema)."""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django_tenants import utils as tenant_utils
from drf_spectacular.utils import extend_schema
from rest_framework.authentication import BaseAuthentication
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.request import Request

from releases.sync import handle_sync_request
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
