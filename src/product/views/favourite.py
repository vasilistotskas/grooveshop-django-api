from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_view
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
)
from core.api.serializers import ErrorResponseSerializer
from core.api.views import BaseModelViewSet
from product.filters.favourite import ProductFavouriteFilter
from product.models.favourite import ProductFavourite
from product.serializers.favourite import (
    ProductDetailResponseSerializer,
    ProductFavouriteByProductsRequestSerializer,
    ProductFavouriteByProductsResponseSerializer,
    ProductFavouriteDetailSerializer,
    ProductFavouriteSerializer,
    ProductFavouriteWriteSerializer,
)
from tenant.features import feature_gates
from tenant.membership import is_store_staff

serializers_config: SerializersConfig = {
    "list": ActionConfig(response=ProductFavouriteSerializer),
    "retrieve": ActionConfig(response=ProductFavouriteDetailSerializer),
    "create": ActionConfig(
        request=ProductFavouriteWriteSerializer,
        response=ProductFavouriteWriteSerializer,
    ),
    "update": ActionConfig(
        request=ProductFavouriteWriteSerializer,
        response=ProductFavouriteWriteSerializer,
    ),
    "partial_update": ActionConfig(
        request=ProductFavouriteWriteSerializer,
        response=ProductFavouriteWriteSerializer,
    ),
    "product": ActionConfig(
        response=ProductDetailResponseSerializer,
        operation_id="getProductFavouriteProduct",
        summary=_("Get favourite product details"),
        description=_(
            "Get detailed information about the product in this favourite entry."
        ),
        tags=["Product Favourites"],
    ),
    "favourites_by_products": ActionConfig(
        request=ProductFavouriteByProductsRequestSerializer,
        response=ProductFavouriteByProductsResponseSerializer,
        many=True,
        paginated=False,
        operation_id="getProductFavouritesByProducts",
        summary=_("Get favourites by product IDs"),
        description=_(
            "Get favourite entries for the specified product IDs. Requires authentication."
        ),
        tags=["Product Favourites"],
        parameters=[],
    ),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=ProductFavourite,
        display_config={
            "tag": "Product Favourites",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    )
)
class ProductFavouriteViewSet(BaseModelViewSet):
    staff_actions = frozenset(
        {"list", "retrieve", "update", "partial_update", "destroy", "product"}
    )
    queryset = ProductFavourite.objects.all()
    filterset_class = ProductFavouriteFilter

    def get_permissions(self):
        # Merchant feature gates always fire first (404 when disabled).
        return [
            *(gate() for gate in feature_gates("favourites")),
            IsAuthenticated(),
        ]

    ordering_fields = [
        "id",
        "user_id",
        "product_id",
        "created_at",
        "updated_at",
    ]
    ordering = ["-created_at"]
    search_fields = [
        "user__username",
        "product__translations__name",
    ]
    serializers_config = serializers_config

    def get_queryset(self):
        # Schema generation and unit tests may instantiate the viewset
        # without a live request — fall back to the unscoped optimised
        # queryset in that case (DRF won't actually invoke list/retrieve
        # without a real request, so this only affects introspection).
        request = getattr(self, "request", None)
        staff_view = bool(request and is_store_staff(request.user))

        if staff_view or request is None:
            if self.action == "list":
                return ProductFavourite.objects.for_list()
            return ProductFavourite.objects.for_detail()
        if self.action == "list":
            return ProductFavourite.objects.for_list().filter(user=request.user)
        return ProductFavourite.objects.for_detail().filter(user=request.user)

    def create(self, request, *args, **kwargs):
        req_serializer = self.get_request_serializer()
        request_serializer = req_serializer(
            data=request.data, context=self.get_serializer_context()
        )
        request_serializer.is_valid(raise_exception=True)
        request_serializer.save(user=request.user)

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            request_serializer.instance, context=self.get_serializer_context()
        )

        headers = self.get_success_headers(response_serializer.data)
        return Response(
            response_serializer.data,
            status=status.HTTP_201_CREATED,
            headers=headers,
        )

    @action(detail=True, methods=["GET"])
    def product(self, request, *args, **kwargs):
        product_favourite = self.get_object()

        self.ordering_fields = []
        self.ordering = []
        self.search_fields = []

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            product_favourite.product, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=["POST"],
        pagination_class=None,
        permission_classes=[IsAuthenticated],
    )
    def favourites_by_products(self, request, *args, **kwargs):
        user = request.user
        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        product_ids = request_serializer.validated_data["product_ids"]
        favourites = ProductFavourite.objects.filter(
            user=user, product_id__in=product_ids
        ).select_related("user", "product")

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(favourites, many=True)
        return Response(response_serializer.data, status=status.HTTP_200_OK)
