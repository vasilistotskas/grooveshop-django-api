"""Public-facing ACS shipment views: label download, cancel, tracking.

* ``AcsLabelView``    — owner / admin / guest-with-uuid downloads the
                        voucher PDF.
* ``AcsCancelView``   — admin-only cancellation via ACS_Delete_Voucher.
* ``AcsTrackingView`` — owner / admin / guest reads the latest tracking
                        snapshot + events for the order.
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
from shipping_acs.exceptions import AcsAPIError
from shipping_acs.models import AcsShipment
from shipping_acs.serializers import AcsShipmentDetailSerializer
from shipping_acs.services.documents import AcsDocuments
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from tenant.membership import is_store_staff

logger = logging.getLogger(__name__)


class AcsLabelView(APIView):
    """Stream the ACS voucher label PDF.

    Permission model mirrors the BoxNow label view: authenticated
    owner, staff, or guest with a matching ``?uuid=`` query parameter
    (``IsOwnerOrAdminOrGuest`` checked against the related Order).
    """

    staff_actions = frozenset({"get"})

    permission_classes = [IsOwnerOrAdminOrGuest]
    serializer_class = AcsShipmentDetailSerializer

    @extend_schema(
        operation_id="getAcsLabel",
        summary="Download ACS voucher label PDF",
        description=(
            "Fetches the ACS PDF label for the given voucher number and"
            " streams it as an attachment.  Accessible by the order"
            " owner, staff, or a guest with the order UUID."
        ),
        tags=["ACS shipments"],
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
    def get(self, request: Request, voucher_no: str) -> FileResponse:
        try:
            shipment = AcsShipment.objects.select_related("order").get(
                voucher_no=voucher_no
            )
        except AcsShipment.DoesNotExist as exc:
            raise NotFound(
                f"No ACS shipment found with voucher {voucher_no!r}.",
                code="shipment_not_found",
            ) from exc

        self.check_object_permissions(request, shipment.order)
        if shipment.standing_number is None:
            raise NotFound(
                f"Voucher {voucher_no!r} was canceled and has no label.",
                code="shipment_missing",
            )

        pdf_bytes = AcsDocuments.fetch_label_bytes(
            shipment, by_store_staff=is_store_staff(request.user)
        )
        return FileResponse(
            io.BytesIO(pdf_bytes),
            content_type="application/pdf",
            as_attachment=True,
            filename=f"acs_{voucher_no}.pdf",
        )


class AcsCancelView(APIView):
    """Cancel an ACS voucher (admin-only)."""

    # `StoreStaffModelPermissions` is a `DjangoModelPermissions`
    # subclass, and DRF's `_queryset(view)` asserts that the view has a
    # `queryset` or `get_queryset()` — it needs the model to build the
    # permission codename. On an `APIView` there is neither, so every
    # AUTHENTICATED caller hit `AssertionError` and got a 500; an
    # anonymous one was refused first, which is why the endpoint looked
    # like it worked. `.none()` gives the permission its model without
    # fetching a row, the same shape the viewsets in this codebase use.
    queryset = AcsShipment.objects.none()
    permission_classes = [StoreStaffModelPermissions]
    serializer_class = AcsShipmentDetailSerializer

    @extend_schema(
        operation_id="cancelAcsShipment",
        summary="Cancel an ACS voucher",
        description=(
            "Admin-only.  Calls ACS_Delete_Voucher.  Only valid before "
            "the voucher is issued in a pickup list."
        ),
        tags=["ACS shipments"],
        request=ShipmentCancelRequestSerializer,
        responses={
            200: inline_serializer(
                name="AcsCancelResponse",
                fields={
                    "status": serializers.CharField(),
                    "voucher_no": serializers.CharField(),
                },
            ),
            400: ErrorResponseSerializer,
            403: None,
            404: None,
            409: None,
            503: None,
        },
    )
    def post(self, request: Request, voucher_no: str) -> Response:
        try:
            shipment = AcsShipment.objects.select_related("order").get(
                voucher_no=voucher_no
            )
        except AcsShipment.DoesNotExist as exc:
            raise NotFound(
                f"No ACS shipment found with voucher {voucher_no!r}.",
                code="shipment_not_found",
            ) from exc

        request_serializer = ShipmentCancelRequestSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        reason: str = request_serializer.validated_data["reason"]
        try:
            AcsVoucherRepairs.cancel_voucher(shipment, reason=reason)
        except CarrierUnavailableError as exc:
            # ACS gave no answer, or the work is already running here:
            # retry later, not a refusal (#650).
            logger.warning(
                "ACS cancel not answered | voucher_no=%s | %s",
                voucher_no,
                exc,
            )
            raise unanswered(exc) from exc
        except AcsAPIError as exc:
            logger.warning(
                "ACS cancel failed | voucher_no=%s | msg=%s",
                voucher_no,
                exc,
            )
            # ``exc.error_message`` is the verbatim ACS business message —
            # unlike ``str(exc)`` it is never raw exception text
            # (CodeQL py/stack-trace-exposure).
            return Response(
                {
                    "detail": exc.error_message
                    or "ACS rejected the cancellation.",
                    "code": "acs_cancellation_rejected",
                },
                status=400,
            )

        return Response(
            {"status": "cancelled", "voucher_no": voucher_no},
            status=200,
        )


class AcsTrackingView(APIView):
    """Return the shipment + last 50 events for ``voucher_no``."""

    staff_actions = frozenset({"get"})

    permission_classes = [IsOwnerOrAdminOrGuest]
    serializer_class = AcsShipmentDetailSerializer

    @extend_schema(
        operation_id="getAcsTracking",
        summary="Read ACS shipment tracking snapshot",
        tags=["ACS shipments"],
        responses={200: AcsShipmentDetailSerializer},
    )
    def get(self, request: Request, voucher_no: str) -> Response:
        try:
            shipment = (
                AcsShipment.objects.select_related(
                    "order", "station_destination", "pickup_list"
                )
                .prefetch_related("events")
                .get(voucher_no=voucher_no)
            )
        except AcsShipment.DoesNotExist as exc:
            raise NotFound(
                f"No ACS shipment found with voucher {voucher_no!r}.",
                code="shipment_not_found",
            ) from exc

        self.check_object_permissions(request, shipment.order)
        serializer = self.serializer_class(
            shipment, context={"request": request}
        )
        return Response(serializer.data)
