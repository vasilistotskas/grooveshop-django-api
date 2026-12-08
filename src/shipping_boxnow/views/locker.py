"""BoxNow locker viewset — public read-only endpoints.

Lockers are public data (no auth required).  The `nearest` action
proxies the BoxNow address-delivery-check API to find the closest
locker for a given address.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_view
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from cart.services import cart_item_pairs
from cart.views.cart_schema import CART_TOKEN_HEADERS
from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
    crud_config,
)
from core.api.serializers import ErrorResponseSerializer
from core.api.views import BaseModelViewSet
from core.utils.views import cache_methods
from shipping.api_errors import CarrierUnavailable
from shipping.exceptions import (
    CarrierUnavailableError,
    ShippingParcelTooLargeError,
)
from shipping_boxnow import client as boxnow_client
from shipping_boxnow.exceptions import BoxNowAPIError
from shipping_boxnow.filters import BoxNowLockerFilter
from shipping_boxnow.models import BoxNowLocker
from shipping_boxnow.packing import resolve_compartment_size
from shipping_boxnow.serializers import (
    BoxNowLockerDetailSerializer,
    BoxNowLockerSerializer,
    BoxNowNearestLockerRequestSerializer,
    BoxNowNearestLockerResponseSerializer,
)
from shipping_boxnow.throttles import BoxNowNearestThrottle

logger = logging.getLogger(__name__)

serializers_config: SerializersConfig = {
    **crud_config(
        list=BoxNowLockerSerializer,
        detail=BoxNowLockerDetailSerializer,
    ),
    "nearest": ActionConfig(
        request=BoxNowNearestLockerRequestSerializer,
        response=BoxNowNearestLockerResponseSerializer,
        summary="Find nearest BoxNow locker",
        description=(
            "Accepts a delivery address and returns the closest"
            " available BoxNow locker by calling the BoxNow"
            " address-delivery-check API."
        ),
        tags=["BoxNow lockers"],
        parameters=CART_TOKEN_HEADERS,
        responses={503: ErrorResponseSerializer},
    ),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=BoxNowLocker,
        display_config={
            "tag": "BoxNow lockers",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
        include_language_param=False,
    )
)
@cache_methods(settings.DEFAULT_CACHE_TTL, methods=["list", "retrieve"])
class BoxNowLockerViewSet(BaseModelViewSet):
    """Read-only viewset for BoxNow locker locations."""

    queryset = BoxNowLocker.objects.filter(is_active=True)
    serializers_config = serializers_config
    permission_classes = [AllowAny]
    filterset_class = BoxNowLockerFilter
    search_fields = [
        "external_id",
        "name",
        "title",
        "address_line_1",
        "postal_code",
    ]
    ordering_fields = [
        "external_id",
        "postal_code",
        "last_synced_at",
        "created_at",
    ]
    ordering = ["postal_code", "external_id"]

    # Disable write actions — this viewset is read-only.
    http_method_names = ["get", "post", "head", "options"]

    @action(
        detail=False,
        methods=["post"],
        permission_classes=[AllowAny],
        throttle_classes=[BoxNowNearestThrottle],
        url_path="nearest",
    )
    def nearest(self, request):
        """Find the nearest BoxNow locker for a delivery address.

        Delegates to ``BoxNowClient.find_closest_locker()`` which calls
        the BoxNow ``checkAddressDelivery`` endpoint.  Returns a single
        locker object (external ID, name, address) on success. BoxNow's
        refusal (P422 address not found, P423 no locker near it) is a 400
        with BoxNow's code; BoxNow giving no answer is a 503
        ``carrier_unavailable``.
        """
        serializer = BoxNowNearestLockerRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        vd = serializer.validated_data
        # Only lockers with a free compartment of the size this cart
        # needs: derived from the caller's cart (``X-Cart-Id``), the
        # store default when it names none.
        try:
            compartment_size = resolve_compartment_size(
                cart_item_pairs(request)
            )
        except ShippingParcelTooLargeError as exc:
            raise ValidationError(
                {
                    "detail": _(
                        "The cart is too large for the selected shipping "
                        "method."
                    )
                },
                code="parcel_too_large",
            ) from exc
        try:
            locker = boxnow_client.BoxNowClient().find_closest_locker(
                city=vd["city"],
                street=vd["street"],
                postal_code=vd["postal_code"],
                region=vd.get("region", "el-GR"),
                compartment_size=compartment_size,
            )
        except CarrierUnavailableError as exc:
            # BoxNow gave no answer (a 5xx, a timeout, a connection or
            # auth failure, no credentials): an outage, never "no locker
            # here", so a caller can tell the two apart (#650).
            logger.warning("BoxNow nearest-locker unavailable | %s", exc)
            raise CarrierUnavailable from exc
        except BoxNowAPIError as exc:
            logger.warning(
                "BoxNow nearest-locker API error | code=%s | msg=%s",
                exc.code,
                exc,
            )
            # ``exc.message`` is the parsed BoxNow business message —
            # unlike ``str(exc)`` it is never raw exception text
            # (CodeQL py/stack-trace-exposure).
            return Response(
                {
                    "detail": exc.message or "No nearby locker could be found.",
                    "code": exc.code,
                },
                status=400,
            )

        response_serializer = BoxNowNearestLockerResponseSerializer(locker)
        return Response(response_serializer.data, status=200)
