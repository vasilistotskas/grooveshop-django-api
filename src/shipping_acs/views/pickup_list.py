"""Admin-only ACS pickup-list views.

* ``AcsPickupListIssueView`` — manual override for the daily Celery
  beat task; calls the same service method.
* ``AcsPickupListManifestView`` — streams the manifest PDF for a
  specific pickup list.
"""

from __future__ import annotations

import io
import logging

from django.http import FileResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api.permissions import StoreStaffModelPermissions
from shipping_acs.models import AcsPickupList
from shipping_acs.serializers import AcsPickupListSerializer
from shipping_acs.services.documents import AcsDocuments
from shipping_acs.services.pickup_lists import AcsPickupLists

logger = logging.getLogger(__name__)


class AcsPickupListIssueView(APIView):
    """Issue today's ACS pickup list on demand."""

    # `StoreStaffModelPermissions` is a `DjangoModelPermissions`
    # subclass, and DRF's `_queryset(view)` asserts that the view has a
    # `queryset` or `get_queryset()` — it needs the model to build the
    # permission codename. On an `APIView` there is neither, so every
    # AUTHENTICATED caller hit `AssertionError` and got a 500; an
    # anonymous one was refused first, which is why the endpoint looked
    # like it worked. `.none()` gives the permission its model without
    # fetching a row, the same shape the viewsets in this codebase use.
    queryset = AcsPickupList.objects.none()
    permission_classes = [StoreStaffModelPermissions]

    @extend_schema(
        operation_id="issueAcsPickupList",
        summary="Issue today's ACS pickup list",
        description=(
            "Admin override for the daily Celery beat task. Calls "
            "AcsPickupLists.issue_daily_pickup_list. Returns the new "
            "pickup list, or 204 when no candidate vouchers exist."
        ),
        request=None,
        responses={
            201: AcsPickupListSerializer,
            204: None,
            403: None,
        },
        tags=["ACS pickup lists"],
    )
    def post(self, request: Request) -> Response:
        pickup_list = AcsPickupLists.issue_daily_pickup_list(
            issued_by_id=request.user.id
            if request.user.is_authenticated
            else None
        )
        if pickup_list is None:
            return Response(status=204)
        serializer = AcsPickupListSerializer(pickup_list)
        return Response(serializer.data, status=201)


class AcsPickupListManifestView(APIView):
    """Download the manifest PDF for a specific pickup list."""

    # `StoreStaffModelPermissions` is a `DjangoModelPermissions`
    # subclass, and DRF's `_queryset(view)` asserts that the view has a
    # `queryset` or `get_queryset()` — it needs the model to build the
    # permission codename. On an `APIView` there is neither, so every
    # AUTHENTICATED caller hit `AssertionError` and got a 500; an
    # anonymous one was refused first, which is why the endpoint looked
    # like it worked. `.none()` gives the permission its model without
    # fetching a row, the same shape the viewsets in this codebase use.
    queryset = AcsPickupList.objects.none()
    permission_classes = [StoreStaffModelPermissions]

    @extend_schema(
        operation_id="getAcsPickupListManifest",
        summary="Download ACS pickup-list manifest PDF",
        tags=["ACS pickup lists"],
        # The ``(status, media_type)`` key, not a bare ``200``: these
        # views stream ``content_type="application/pdf"``, but a bare
        # key inherits the view's JSON renderer and put an
        # ``application/json`` 200 in the schema. Same correction, and
        # the same reasoning, as ``getShipmentLabelForOrder`` in
        # ``src/order/views/order/schema.py``.
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            404: None,
        },
    )
    def get(self, request: Request, pickup_list_no: str) -> FileResponse:
        try:
            pickup_list = AcsPickupList.objects.get(
                pickup_list_no=pickup_list_no
            )
        except AcsPickupList.DoesNotExist as exc:
            raise NotFound(
                f"No ACS pickup list with number {pickup_list_no!r}.",
                code="pickup_list_not_found",
            ) from exc

        pdf_bytes = AcsDocuments.fetch_pickup_list_pdf(pickup_list)
        return FileResponse(
            io.BytesIO(pdf_bytes),
            content_type="application/pdf",
            as_attachment=True,
            filename=f"acs_pickup_list_{pickup_list_no}.pdf",
        )
