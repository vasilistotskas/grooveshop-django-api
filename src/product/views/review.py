from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_view
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
    crud_config,
)
from core.api.permissions import IsOwnerOrAdmin
from core.api.serializers import ErrorResponseSerializer
from core.api.views import BaseModelViewSet
from core.filters.camel_case_ordering import ActionOrdering
from core.store_settings import store_setting
from product.filters.review import ProductReviewFilter
from product.managers.review import purchase_items
from product.models.review import ProductReview
from product.serializers.product import ProductSerializer
from product.serializers.review import (
    ProductReviewDetailSerializer,
    ProductReviewSerializer,
    ProductReviewWriteSerializer,
)
from tenant.features import feature_gates
from tenant.membership import is_store_staff
from user.services.subscription import lock_account

serializers_config: SerializersConfig = {
    **crud_config(
        list=ProductReviewSerializer,
        detail=ProductReviewDetailSerializer,
        write=ProductReviewWriteSerializer,
    ),
    "user_product_review": ActionConfig(
        response=ProductReviewDetailSerializer,
        operation_id="getUserProductReview",
        summary=_("Get user's review for a product"),
        description=_(
            "Get the current user's review for a specific product. Requires authentication."
        ),
        tags=["Product Reviews"],
    ),
    "product": ActionConfig(
        response=ProductSerializer,
        operation_id="getProductReviewProduct",
        summary=_("Get reviewed product details"),
        description=_(
            "Get detailed information about the product this review is for."
        ),
        tags=["Product Reviews"],
    ),
}


# The sort contract of a list of reviews. Shared with ``ProductViewSet.
# reviews``, which paginates ProductReview rows from the product viewset
# and therefore cannot inherit that viewset's ``ordering_fields``.
PRODUCT_REVIEW_ORDERING = ActionOrdering(
    fields=(
        "id",
        "user_id",
        "product_id",
        "rate",
        "status",
        "is_published",
        "created_at",
        "updated_at",
        "published_at",
    ),
    default=("-created_at",),
)


@extend_schema_view(
    **create_schema_view_config(
        model_class=ProductReview,
        display_config={
            "tag": "Product Reviews",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    )
)
class ProductReviewViewSet(BaseModelViewSet):
    staff_actions = frozenset(
        {"list", "retrieve", "update", "partial_update", "destroy", "product"}
    )
    filterset_class = ProductReviewFilter
    ordering_fields = list(PRODUCT_REVIEW_ORDERING.fields)
    ordering = list(PRODUCT_REVIEW_ORDERING.default)
    search_fields = [
        "product__translations__name",
        "translations__comment",
    ]
    serializers_config = serializers_config

    def get_queryset(self):
        if self.action == "list":
            queryset = ProductReview.objects.for_list()
        else:
            queryset = ProductReview.objects.for_detail()

        return queryset.visible_to(self.request.user)

    def get_permissions(self):
        if self.action in [
            "create",
            "update",
            "partial_update",
            "destroy",
            "user_product_review",
        ]:
            self.permission_classes = [IsOwnerOrAdmin]
        # Merchant feature gates always fire first (404 when disabled).
        return [
            *(gate() for gate in feature_gates("product_reviews")),
            *super().get_permissions(),
        ]

    def get_object_for_update(self):
        """The customer's account is locked before their review: turning the
        notice of an answer on writes the account's email choices, and the
        erasure takes the account first and its reviews after."""
        user = self.request.user
        if user.is_authenticated and not is_store_staff(user):
            lock_account(user.pk)
        return super().get_object_for_update()

    def perform_create(self, serializer):
        product = serializer.validated_data["product"]
        # A product not on sale is reviewed only by who bought it: the answer
        # shows the product.
        purchase_required = not product.is_purchasable or store_setting(
            "PRODUCT_REVIEWS_PURCHASE_REQUIRED"
        )
        if (
            purchase_required
            and not purchase_items(
                user=self.request.user, product=product
            ).exists()
        ):
            raise ValidationError(
                {
                    "product": _(
                        "You must have purchased this product to review it."
                    )
                },
                code="must_have_purchased",
            )
        serializer.save(user=self.request.user)

    @action(detail=True, methods=["GET"])
    def user_product_review(self, request, *args, **kwargs):
        user_id = request.user.id

        try:
            review = (
                ProductReview.objects.with_answer()
                .with_verified_purchase()
                .get(user_id=user_id, product_id=kwargs["pk"])
            )
            response_serializer_class = self.get_response_serializer()
            response_serializer = response_serializer_class(
                review, context=self.get_serializer_context()
            )
            return Response(response_serializer.data, status=status.HTTP_200_OK)

        except ProductReview.DoesNotExist:
            return Response(
                {
                    "detail": _("Review does not exist"),
                    "code": "review_not_found",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

    @action(detail=True, methods=["GET"])
    def product(self, request, *args, **kwargs):
        review = self.get_object()

        self.ordering_fields = []
        self.ordering = []
        self.search_fields = []

        product = review.product
        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            product, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)
