from __future__ import annotations

from django.conf import settings
from drf_spectacular.utils import extend_schema_view

from core.api.action_config import (
    SerializersConfig,
    create_schema_view_config,
    crud_config,
)
from core.api.permissions import StoreStaffModelPermissions
from core.api.serializers import ErrorResponseSerializer
from core.api.views import BaseModelViewSet
from core.utils.views import cache_methods
from pay_way.filters import PayWayFilter
from pay_way.models import PayWay
from pay_way.serializers import (
    PayWaySerializer,
    PayWayWriteSerializer,
)
from pay_way.services import PayWayService
from tenant.membership import is_store_staff

serializers_config: SerializersConfig = {
    **crud_config(
        list=PayWaySerializer,
        detail=PayWaySerializer,
        write=PayWayWriteSerializer,
    ),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=PayWay,
        display_config={
            "tag": "Payment methods",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    )
)
@cache_methods(settings.DEFAULT_CACHE_TTL, methods=["list", "retrieve"])
class PayWayViewSet(BaseModelViewSet):
    staff_actions = frozenset({"list", "retrieve"})
    queryset = PayWay.objects.all()
    serializers_config = serializers_config
    filterset_class = PayWayFilter
    ordering_fields = [
        "id",
        "created_at",
        "updated_at",
        "cost",
        "free_threshold",
        "provider_code",
        "sort_order",
    ]
    ordering = ["sort_order", "-created_at"]
    search_fields = [
        "provider_code",
        "key",
        "translations__description",
        "translations__instructions",
    ]

    def get_permissions(self):

        if self.action in [
            "create",
            "update",
            "partial_update",
            "destroy",
        ]:
            return [StoreStaffModelPermissions()]
        return super().get_permissions()

    def get_queryset(self):
        qs = (
            PayWay.objects.for_list()
            if self.action == "list"
            else PayWay.objects.for_detail()
        )
        # Hide disabled PayWays from the customer-facing list/retrieve.
        # Staff still see everything so admins can audit/re-enable rows
        # via the DRF API as well as Django admin.
        user = getattr(self.request, "user", None)
        if self.action in {"list", "retrieve"} and not is_store_staff(user):
            qs = PayWayService.shopper_facing(qs)
        return qs
