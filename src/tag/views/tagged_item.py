from __future__ import annotations

from django.conf import settings
from drf_spectacular.utils import extend_schema_view
from rest_framework.permissions import AllowAny

from core.api.action_config import (
    SerializersConfig,
    create_schema_view_config,
    crud_config,
)
from core.api.permissions import StoreStaffModelPermissions
from core.api.serializers import ErrorResponseSerializer
from core.api.views import BaseModelViewSet
from core.utils.views import cache_methods
from product.models.product import Product
from tag.filters.tagged_item import TaggedItemFilter
from tag.models.tagged_item import TaggedItem
from tag.serializers.tagged_item import (
    TaggedItemDetailSerializer,
    TaggedItemSerializer,
    TaggedItemWriteSerializer,
)
from tenant.membership import is_store_staff

serializers_config: SerializersConfig = {
    **crud_config(
        list=TaggedItemSerializer,
        detail=TaggedItemDetailSerializer,
        write=TaggedItemWriteSerializer,
    ),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=TaggedItem,
        display_config={
            "tag": "Tagged Items",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    )
)
@cache_methods(settings.DEFAULT_CACHE_TTL, methods=["list", "retrieve"])
class TaggedItemViewSet(BaseModelViewSet):
    queryset = TaggedItem.objects.all()
    serializers_config = serializers_config
    filterset_class = TaggedItemFilter

    def get_queryset(self):
        # The serializer touches tag (translated), content_type and the
        # content_object GenericForeignKey per row — without the manager's
        # select_related/prefetch_related every cache-cold list/retrieve
        # is an N+1. Mirrors the get_queryset pattern used by every other
        # viewset in the codebase.
        if self.action == "list":
            items = TaggedItem.objects.for_list()
        else:
            items = TaggedItem.objects.for_detail()
        if is_store_staff(self.request.user):
            return items
        # Each answers with its product, the only model that is tagged.
        return items.filter(object_id__in=Product.objects.active().values("pk"))

    def get_permissions(self):
        # Attaching/detaching tags to arbitrary objects is a staff operation;
        # the default IsAuthenticatedOrReadOnly let ANY authenticated user
        # write TaggedItems (G0391). Mirror TagViewSet: admin-only writes,
        # public reads.
        if self.action in (
            "create",
            "update",
            "partial_update",
            "destroy",
        ):
            return [StoreStaffModelPermissions()]
        return [AllowAny()]

    ordering_fields = [
        "id",
        "created_at",
        "updated_at",
        "object_id",
        "tag__translations__label",
    ]
    ordering = ["-created_at"]
    search_fields = ["tag__translations__label", "content_type__model"]
