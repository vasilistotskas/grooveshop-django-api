"""Staff API for the store's brand guide, its history and restore."""

from __future__ import annotations

from typing import Any

from django.db.models import QuerySet
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework.request import Request
from rest_framework.response import Response
from simple_history.utils import get_history_manager_for_model

from agent.staff_auth import AgentBuilderAccess
from builder import brand_guide
from builder.errors import NotFoundError
from builder.models import BrandGuide
from builder.schema import (
    AGENT_REFUSED,
    BRAND_GUIDE_IF_MATCH,
    NOT_FOUND,
    REVISION_ERRORS,
    TAGS,
)
from builder.serializers import (
    BrandGuideHistoryEntrySerializer,
    BrandGuideSerializer,
    BrandGuideWriteSerializer,
)
from builder.views.base import (
    StaffListView,
    StaffView,
    etagged,
    expected_revision,
)
from core.api.permissions import StoreStaffModelPermissions
from core.api.serializers import ErrorResponseSerializer
from tenant.staff_actors import resolve_staff


class BrandGuideView(StaffView):
    queryset = BrandGuide.objects.none()

    @extend_schema(
        tags=TAGS,
        responses={200: BrandGuideSerializer},
        description=(
            "Read the store's brand guide, its served languages and field "
            "caps. When no guide has been saved yet, returns defaults with "
            "`revision: 0`."
        ),
    )
    def get(self, request: Request) -> Response:
        guide = BrandGuide.objects.first()
        payload = brand_guide.serialize_guide(guide)
        return etagged(
            Response(BrandGuideSerializer(payload).data),
            payload["revision"],
        )

    @extend_schema(
        tags=TAGS,
        parameters=[BRAND_GUIDE_IF_MATCH],
        request=BrandGuideWriteSerializer,
        responses={
            200: BrandGuideSerializer,
            400: OpenApiResponse(response=ErrorResponseSerializer),
            **REVISION_ERRORS,
            **AGENT_REFUSED,
        },
        description=(
            "Replace the store's brand guide. Only a store admin or owner "
            "may save it; AI apps are refused with 403 "
            "`agent_cannot_publish`."
        ),
    )
    def put(self, request: Request) -> Response:
        guide = brand_guide.save_guide(
            request.user,
            data=request.data,
            expected_revision=expected_revision(request),
        )
        payload = brand_guide.serialize_guide(guide)
        return etagged(
            Response(BrandGuideSerializer(payload).data),
            payload["revision"],
        )


class BrandGuideHistoryListView(StaffListView):
    queryset = BrandGuide.objects.none()
    serializer_class = BrandGuideHistoryEntrySerializer

    def get_queryset(self) -> QuerySet[Any]:
        return get_history_manager_for_model(BrandGuide).order_by(
            "-history_date", "-history_id"
        )

    @extend_schema(
        tags=TAGS,
        responses={200: BrandGuideHistoryEntrySerializer(many=True)},
        description=(
            "History of the store's brand guide, newest first, paginated."
        ),
    )
    def get(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self.list(request, *args, **kwargs)

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        items = list(page if page is not None else queryset)
        staff_by_id = resolve_staff(item.history_user_id for item in items)
        serializer = self.get_serializer(
            items,
            many=True,
            context={
                **self.get_serializer_context(),
                "staff_by_id": staff_by_id,
            },
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)


class BrandGuideHistoryDetailView(StaffView):
    queryset = BrandGuide.objects.none()

    @extend_schema(
        tags=TAGS,
        responses={200: BrandGuideSerializer, **NOT_FOUND},
        description=(
            "One historical snapshot of the store's brand guide, in the "
            "same shape as `GET builder/brand-guide`."
        ),
    )
    def get(self, request: Request, history_id: int) -> Response:
        entry = (
            get_history_manager_for_model(BrandGuide)
            .filter(history_id=history_id)
            .first()
        )
        if entry is None:
            raise NotFoundError()
        payload = brand_guide.serialize_history_snapshot(entry)
        return Response(BrandGuideSerializer(payload).data)


class RestoreGuidePermissions(StoreStaffModelPermissions):
    """A restore writes a new revision of the guide: it needs ``change``,
    as ``brand_guide.restore_guide`` does, not DRF's ``add`` for a POST."""

    perms_map = {
        **StoreStaffModelPermissions.perms_map,
        "POST": ["%(app_label)s.change_%(model_name)s"],
    }


class BrandGuideRestoreView(StaffView):
    queryset = BrandGuide.objects.none()
    permission_classes = [AgentBuilderAccess, RestoreGuidePermissions]

    @extend_schema(
        tags=TAGS,
        parameters=[BRAND_GUIDE_IF_MATCH],
        request=None,
        responses={
            200: BrandGuideSerializer,
            400: OpenApiResponse(response=ErrorResponseSerializer),
            **NOT_FOUND,
            **REVISION_ERRORS,
            **AGENT_REFUSED,
        },
        description=(
            "Restore a historical brand guide snapshot as a new revision. "
            "The snapshot is validated against today's served languages "
            "before anything is written. AI apps are refused with 403 "
            "`agent_cannot_publish`."
        ),
    )
    def post(self, request: Request, history_id: int) -> Response:
        guide = brand_guide.restore_guide(
            request.user,
            history_id=history_id,
            expected_revision=expected_revision(request),
        )
        payload = brand_guide.serialize_guide(guide)
        return etagged(
            Response(BrandGuideSerializer(payload).data),
            payload["revision"],
        )
