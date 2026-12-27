"""BoxNow shipment label download and cancellation views.

Both views operate on ``BoxNowShipment`` objects looked up by
``parcel_id`` (the 10-digit BoxNow voucher number).

* ``BoxNowLabelView``  — streams the label PDF to the caller.
* ``BoxNowCancelView`` — admin-only cancellation via the BoxNow API.
"""

from __future__ import annotations

import io
import logging

from django.http import FileResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api.permissions import (
    IsOwnerOrAdminOrGuest,
    StoreStaffModelPermissions,
)
from core.api.serializers import ErrorResponseSerializer
from order.serializers.order_actions import ShipmentCancelRequestSerializer
from shipping.api_errors import unanswered
from shipping.exceptions import CarrierUnavailableError
from shipping_boxnow.exceptions import BoxNowAPIError
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.serializers import BoxNowShipmentSerializer
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.services.labels import BoxNowLabels

logger = logging.getLogger(__name__)


class BoxNowLabelView(APIView):
    """Stream the BoxNow parcel label PDF.

    Permission model mirrors the order-detail rules:
    authenticated owner, staff, or guest with a matching UUID query
    parameter (``IsOwnerOrAdminOrGuest`` is evaluated against the
    related Order object).
    """

    staff_actions = frozenset({"get"})

    permission_classes = [IsOwnerOrAdminOrGuest]
    serializer_class = BoxNowShipmentSerializer

    @extend_schema(
        operation_id="getBoxNowLabel",
        summary="Download BoxNow parcel label PDF",
        description=(
            "Fetches the BoxNow label PDF for the given parcel ID and"
            " streams it as an attachment.  Accessible by the order"
            " owner, staff, or a guest with the order UUID."
        ),
        tags=["BoxNow shipments"],
        # The ``(status, media_type)`` key, not a bare ``200``: these
        # views stream ``content_type="application/pdf"``, but a bare
        # key inherits the view's JSON renderer and put an
        # ``application/json`` 200 in the schema. Same correction, and
        # the same reasoning, as ``getShipmentLabelForOrder`` in
        # ``src/order/views/order/schema.py``.
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            403: None,
            404: None,
        },
    )
    def get(self, request: Request, parcel_id: str) -> FileResponse:
        """Return the label PDF for ``parcel_id``."""
        try:
            shipment = BoxNowShipment.objects.select_related("order").get(
                parcel_id=parcel_id
            )
        except BoxNowShipment.DoesNotExist:
            raise NotFound(
                f"No shipment found with parcel ID {parcel_id!r}.",
                code="shipment_not_found",
            )

        # Enforce IsOwnerOrAdminOrGuest against the Order.
        self.check_object_permissions(request, shipment.order)
        if shipment.standing_number is None:
            raise NotFound(
                f"Parcel {parcel_id!r} was canceled and has no label.",
                code="shipment_missing",
            )

        label_bytes: bytes = BoxNowLabels.fetch_label_bytes(shipment)
        return FileResponse(
            io.BytesIO(label_bytes),
            content_type="application/pdf",
            as_attachment=True,
            filename=f"boxnow_{parcel_id}.pdf",
        )


class BoxNowCancelView(APIView):
    """Cancel a BoxNow parcel (admin-only).

    Calls the BoxNow cancellation API and marks
    ``BoxNowShipment.cancel_requested_at``.  Only permitted when the
    parcel is in ``NEW`` state per BoxNow docs.
    """

    # `StoreStaffModelPermissions` is a `DjangoModelPermissions`
    # subclass, and DRF's `_queryset(view)` asserts that the view has a
    # `queryset` or `get_queryset()` — it needs the model to build the
    # permission codename. On an `APIView` there is neither, so every
    # AUTHENTICATED caller hit `AssertionError` and got a 500; an
    # anonymous one was refused first, which is why the endpoint looked
    # like it worked. `.none()` gives the permission its model without
    # fetching a row, the same shape the viewsets in this codebase use.
    queryset = BoxNowShipment.objects.none()
    permission_classes = [StoreStaffModelPermissions]
    serializer_class = BoxNowShipmentSerializer

    @extend_schema(
        operation_id="cancelBoxNowShipment",
        summary="Cancel a BoxNow parcel",
        description=(
            "Admin-only.  Requests parcel cancellation via the BoxNow"
            " API.  Only valid when parcel state is NEW (BoxNow error"
            " P420 otherwise).  Accepts an optional ``reason`` field in"
            " the request body."
        ),
        tags=["BoxNow shipments"],
        request=ShipmentCancelRequestSerializer,
        responses={
            200: inline_serializer(
                name="BoxNowCancelResponse",
                fields={
                    "status": serializers.CharField(),
                    "parcel_id": serializers.CharField(),
                },
            ),
            400: ErrorResponseSerializer,
            403: None,
            404: None,
            409: None,
            503: None,
        },
    )
    def post(self, request: Request, parcel_id: str) -> Response:
        """Cancel the parcel identified by ``parcel_id``."""
        try:
            shipment = BoxNowShipment.objects.select_related("order").get(
                parcel_id=parcel_id
            )
        except BoxNowShipment.DoesNotExist:
            raise NotFound(
                f"No shipment found with parcel ID {parcel_id!r}.",
                code="shipment_not_found",
            )

        request_serializer = ShipmentCancelRequestSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        reason: str = request_serializer.validated_data["reason"]

        try:
            BoxNowCancellation.cancel_shipment(shipment, reason=reason)
        except CarrierUnavailableError as exc:
            # BoxNow gave no answer, or the work is already running here:
            # retry later, not a refusal (#650).
            logger.warning(
                "BoxNow cancel not answered | parcel_id=%s | %s",
                parcel_id,
                exc,
            )
            raise unanswered(exc) from exc
        except BoxNowAPIError as exc:
            logger.warning(
                "BoxNow cancel failed | parcel_id=%s | code=%s | msg=%s",
                parcel_id,
                exc.code,
                exc,
            )
            # ``exc.message`` is the parsed BoxNow business message —
            # unlike ``str(exc)`` it is never raw exception text
            # (CodeQL py/stack-trace-exposure).
            return Response(
                {
                    "detail": exc.message
                    or "BoxNow rejected the cancellation.",
                    "code": exc.code,
                },
                status=400,
            )

        logger.info(
            "BoxNow parcel cancelled by admin | parcel_id=%s | user=%s",
            parcel_id,
            request.user,
        )
        return Response(
            {"status": "cancelled", "parcel_id": parcel_id},
            status=200,
        )
