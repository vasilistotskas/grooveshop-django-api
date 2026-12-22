from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.response import Response

from core.api.serializers import (
    DetailSerializer,
    ErrorResponseSerializer,
)
from meta_capi.browse import report_browse_event
from meta_capi.events import StandardEvent
from meta_capi.serializers import ViewContentRequestSerializer
from meta_capi.throttles import ViewContentThrottle
from tenant.internal import IsInternalCaller, StorefrontTokenAuthentication
from tenant.permissions import IsCatalogueEnabled


# The `ty: ignore` below is explained in `src/search/views/blog.py`.
@extend_schema(  # ty: ignore[invalid-argument-type]
    operation_id="reportViewContent",
    summary=_("Report a product view for Meta"),
    description=_(
        "Called by the storefront's server when a visitor who allowed "
        "advertising opens a product page. Queues Meta's ViewContent for a "
        "store with a pixel and a Conversions API token; otherwise, or "
        "without consent and an event id, nothing is queued. The consent "
        "and the event id are request headers."
    ),
    tags=["Meta CAPI"],
    request=ViewContentRequestSerializer,
    responses={
        202: DetailSerializer,
        400: ErrorResponseSerializer,
        404: ErrorResponseSerializer,
    },
)
@api_view(["POST"])
@authentication_classes([StorefrontTokenAuthentication])
@permission_classes([IsInternalCaller, IsCatalogueEnabled])
@throttle_classes([ViewContentThrottle])
def view_content(request):
    serializer = ViewContentRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    report_browse_event(
        request,
        StandardEvent.VIEW_CONTENT,
        product_id=serializer.validated_data["product"].pk,
        quantity=1,
    )
    return Response({"detail": _("Accepted.")}, status=status.HTTP_202_ACCEPTED)
