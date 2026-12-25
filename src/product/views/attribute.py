from __future__ import annotations

from django.conf import settings
from drf_spectacular.utils import extend_schema_view

from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
)
from core.api.permissions import StoreStaffModelPermissions
from core.api.serializers import ErrorResponseSerializer
from core.api.views import BaseModelViewSet
from core.utils.views import cache_methods
from product.filters.attribute import AttributeFilter
from product.managers.attribute import AttributeQuerySet
from product.models.attribute import Attribute
from product.serializers.attribute import AttributeSerializer
from tenant.permissions import IsCatalogueEnabled

serializers_config: SerializersConfig = {
    "list": ActionConfig(response=AttributeSerializer),
    "retrieve": ActionConfig(response=AttributeSerializer),
    "create": ActionConfig(response=AttributeSerializer),
    "update": ActionConfig(response=AttributeSerializer),
    "partial_update": ActionConfig(response=AttributeSerializer),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=Attribute,
        display_config={
            "tag": "Product Attributes",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    )
)
@cache_methods(settings.DEFAULT_CACHE_TTL, methods=["list", "retrieve"])
class AttributeViewSet(BaseModelViewSet):
    """
    ViewSet for managing product attributes.

    Product attributes define attribute types (e.g., Size, Color, Capacity) that can be
    assigned to products. Each attribute can have multiple values and supports multi-language
    translations.
    """

    queryset = Attribute.objects.all()
    serializer_class = AttributeSerializer
    filterset_class = AttributeFilter
    serializers_config = serializers_config
    ordering_fields = [
        "id",
        "sort_order",
        "created_at",
        "updated_at",
    ]
    ordering = ["sort_order"]
    search_fields = ["translations__name"]

    def get_queryset(self):
        """
        Return optimized queryset with annotations.

        Includes values_count and usage_count annotations for efficient display.
        Uses prefetch_related for translations to minimize database queries.
        """
        queryset = super().get_queryset()
        assert isinstance(queryset, AttributeQuerySet)
        return (
            queryset.with_values_count()
            .with_usage_count()
            .prefetch_related("translations")
        )

    def get_permissions(self):
        """
        Set permissions based on action.

        - Admin only for write operations (create, update, partial_update, destroy)
        - Public read access for list and retrieve
        """
        if self.action in ["create", "update", "partial_update", "destroy"]:
            self.permission_classes = [StoreStaffModelPermissions]
        else:
            self.permission_classes = [IsCatalogueEnabled]

        return super().get_permissions()
