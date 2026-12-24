from __future__ import annotations

from django.conf import settings
from django.db.models import Case, F, IntegerField, Q, When
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema_view,
)
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
    crud_config,
)
from core.api.permissions import StoreStaffModelPermissions
from core.api.serializers import ErrorResponseSerializer
from core.api.throttling import ViewCountThrottle
from core.api.views import BaseModelViewSet
from core.filters.camel_case_ordering import ActionOrdering
from product.filters.product import ProductFilter
from product.models.image import ProductImage
from product.models.product import Product
from product.models.review import ProductReview
from product.serializers.image import ProductImageSerializer
from product.serializers.price_history import ProductPriceHistorySerializer
from product.serializers.product import (
    ProductCardSerializer,
    ProductFeedSerializer,
    ProductRetrieveSerializer,
    ProductWriteSerializer,
)
from product.serializers.review import ProductReviewSerializer
from product.serializers.variant import ProductVariantsResponseSerializer
from product.views.review import PRODUCT_REVIEW_ORDERING
from tag.serializers.tag import TagSerializer
from tenant.features import feature_gates
from tenant.membership import is_store_staff
from tenant.permissions import IsCatalogueEnabled, IsPriceHistoryEnabled

serializers_config: SerializersConfig = {
    **crud_config(
        list=ProductCardSerializer,
        detail=ProductRetrieveSerializer,
        write=ProductWriteSerializer,
    ),
    # The whole catalogue for machine consumers (the agent gateway's
    # product feeds): every attribute, image and the variant group's
    # name, which the storefront's product cards never read. Filtered,
    # sorted and paginated exactly like ``list``.
    "feed": ActionConfig(
        response=ProductFeedSerializer,
        many=True,
        operation_id="listProductFeed",
        summary=_("Product feed"),
        description=_(
            "Active products with all their attributes and images, for "
            "catalogue feeds. Filtered, sorted and paginated like the "
            "product list."
        ),
        tags=["Products"],
    ),
    "update_view_count": ActionConfig(
        responses={204: None},
        operation_id="incrementProductViews",
        summary=_("Increment product view count"),
        description=_("Increment the view count for a product."),
        tags=["Products"],
    ),
    "reviews": ActionConfig(
        response=ProductReviewSerializer,
        many=True,
        operation_id="listProductReviews",
        summary=_("Get product reviews"),
        description=_("Get all reviews for a product with pagination support."),
        tags=["Products"],
        parameters=[
            OpenApiParameter(
                name="id",
                type=int,
                location=OpenApiParameter.PATH,
                description="Product ID",
            ),
            OpenApiParameter(
                name="pagination_type",
                description=_("Pagination strategy type"),
                required=False,
                type=str,
                enum=["pageNumber", "cursor", "limitOffset"],
                default="pageNumber",
            ),
            OpenApiParameter(
                name="page_size",
                description=_("Number of results to return per page"),
                required=False,
                type=int,
                default=20,
            ),
        ],
    ),
    "images": ActionConfig(
        response=ProductImageSerializer,
        many=True,
        paginated=False,
        operation_id="listProductImages",
        summary=_("Get product images"),
        description=_("Get all images for a product."),
        tags=["Products"],
        parameters=[
            OpenApiParameter(
                name="id",
                type=int,
                location=OpenApiParameter.PATH,
                description="Product ID",
            ),
            OpenApiParameter(
                name="language_code",
                description=_("Language code for translations (el, en)"),
                required=False,
                type=str,
                enum=["el", "en"],
                default="el",
                location=OpenApiParameter.QUERY,
            ),
        ],
    ),
    "tags": ActionConfig(
        response=TagSerializer,
        many=True,
        paginated=False,
        operation_id="listProductTags",
        summary=_("Get product tags"),
        description=_("Get all tags associated with a product."),
        tags=["Products"],
        parameters=[
            OpenApiParameter(
                name="id",
                type=int,
                location=OpenApiParameter.PATH,
                description="Product ID",
            ),
        ],
    ),
    "price_history": ActionConfig(
        response=ProductPriceHistorySerializer,
        operation_id="listProductPriceHistory",
        summary=_("Get product price history"),
        description=_(
            "Every period the product's consumer price (VAT included, "
            "promotions that need nothing from the basket applied) was "
            "constant, oldest first. The period in force has no end date."
        ),
        tags=["Products"],
        parameters=[
            OpenApiParameter(
                name="id",
                type=int,
                location=OpenApiParameter.PATH,
                description="Product ID",
            ),
        ],
    ),
    "variants": ActionConfig(
        response=ProductVariantsResponseSerializer,
        operation_id="listProductVariants",
        summary=_("Get product variants"),
        description=_(
            "Get the sibling products in this product's variant group, plus "
            "the variant axes (e.g. Colour, Memory) to render as selectors. "
            "Returns just the product itself when it has no variant group."
        ),
        tags=["Products"],
        parameters=[
            OpenApiParameter(
                name="id",
                type=int,
                location=OpenApiParameter.PATH,
                description="Product ID",
            ),
            OpenApiParameter(
                name="language_code",
                description=_("Language code for translations (el, en)"),
                required=False,
                type=str,
                enum=["el", "en"],
                default="el",
                location=OpenApiParameter.QUERY,
            ),
        ],
    ),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=Product,
        display_config={
            "tag": "Products",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    )
)
class ProductViewSet(BaseModelViewSet):
    """
    ViewSet for managing products.

    Products are the core entities in the e-commerce system. Each product includes
    basic information (name, description, price, stock), images, reviews, tags, and
    attributes. Products support multi-language translations.
    """

    staff_actions = frozenset(
        {
            "list",
            "retrieve",
            "feed",
            "reviews",
            "images",
            "tags",
            "variants",
            "price_history",
        }
    )

    queryset = Product.objects.all()
    serializers_config = serializers_config

    def get_permissions(self):
        if self.action in (
            "create",
            "update",
            "partial_update",
            "destroy",
        ):
            return [StoreStaffModelPermissions()]
        if self.action == "reviews":
            # The product's reviews are the reviews feature: with it off
            # they are gone here too, as on /product/review.
            return [
                IsCatalogueEnabled(),
                *(gate() for gate in feature_gates("product_reviews")),
                AllowAny(),
            ]
        if self.action == "price_history":
            return [IsCatalogueEnabled(), IsPriceHistoryEnabled(), AllowAny()]
        return [IsCatalogueEnabled(), AllowAny()]

    ordering_fields = [
        "price",
        # What the customer pays now, promotions included: the key the
        # storefront's price sort uses. ``price`` is the NET list price.
        "effective_price",
        "created_at",
        "active",
        "availability_priority",
        "view_count",
        "stock",
        # The storefront's product rails sort on these — "most liked",
        # "best rated", "biggest discount" — and DRF's OrderingFilter
        # silently DROPS a field it was not given, so a rail asking for
        # one of them would have rendered the default order under a
        # heading promising something else. `likes_count` and
        # `review_average` are annotations `for_list()` already adds
        # (`with_counts`); `discount_percent` is a column.
        "likes_count",
        "review_average",
        "discount_percent",
        "announced_discount_percent",
    ]
    ordering = ["-availability_priority", "id"]
    # ``reviews`` lists ProductReview rows, so it sorts by the review
    # contract — the product fields above would be wrong columns there.
    # ``feed`` lists products, so it opts into the list's own contract:
    # an extra action is otherwise left unsorted.
    action_ordering = {
        "reviews": PRODUCT_REVIEW_ORDERING,
        "feed": ActionOrdering(
            fields=tuple(ordering_fields), default=tuple(ordering)
        ),
    }
    search_fields = ["translations__name", "translations__description", "slug"]

    def get_filterset_class(self):
        # Custom actions paginate other models, so the product
        # filterset would be a model mismatch there. ``reviews`` sorts
        # through ``action_ordering`` and needs no filterset: the
        # review one cannot be declared here either, because
        # drf-spectacular derives the action's model from the class
        # ``queryset`` (Product) and django-filter asserts on the
        # mismatch while the schema is built.
        if self.action in [
            "reviews",
            "images",
            "tags",
            "variants",
            "price_history",
        ]:
            return None
        return ProductFilter

    def get_queryset(self):
        """
        Return optimized queryset based on action.

        Uses Product.objects.for_list() for list views and
        Product.objects.for_detail() for detail views to avoid N+1 queries.
        """
        if self.action == "reviews":
            return self._reviews_queryset()
        if self.action == "update_view_count":
            # Counting a view is one UPDATE: nothing is read or serialised,
            # so nothing is joined, annotated or prefetched.
            return self._visible_products()

        if self.action == "list":
            # A product card: no attributes, no gallery, no offer kind.
            queryset = Product.objects.for_list()
        elif self.action == "feed":
            queryset = Product.objects.for_feed().with_offer_kind()
        else:
            # ``for_detail()`` deliberately does not filter on ``active``
            # — its docstring says so, because staff must be able to open
            # any product by id. This view is ``AllowAny``, so without
            # the scoping below that made every unreleased draft
            # readable: name, price and SEO copy, at a sequential id.
            # ``for_list()`` has always applied ``.active()``; only the
            # detail path was open.
            queryset = Product.objects.for_detail().with_offer_kind()
            if not is_store_staff(self.request.user):
                queryset = queryset.active()

        # Add availability priority annotation for ordering
        queryset = queryset.annotate(
            availability_priority=Case(
                When(Q(active=True) & Q(stock__gt=0), then=1),
                default=0,
                output_field=IntegerField(),
            )
        )
        return queryset

    def _visible_products(self):
        """The products this caller may reach by id, loaded bare.

        Not deleted, plus ``active`` for everyone but store staff: the
        detail route's rule, without its joins and prefetches.
        """
        products = Product.objects.exclude_deleted()
        if not is_store_staff(self.request.user):
            products = products.active()
        return products

    def _reviews_queryset(self):
        """The reviews of the product in the URL, as this caller may see them.

        Lives in ``get_queryset`` (not the action body) so the action
        reads like every other listing — ``filter_queryset(
        get_queryset())`` — and the ordering backend runs on the review
        rows. Schema generation instantiates the view without URL
        kwargs, hence the empty queryset then.

        The product is scoped like the detail route (not deleted, plus
        ``active`` for non-staff), so the reviews of soft-deleted and
        unreleased products stay unreachable. Only its existence is
        checked, so it is loaded bare: ``for_detail`` would prefetch
        its translations, images, attributes and tags for nothing.
        """
        pk = self.kwargs.get("pk")
        if pk is None:
            return ProductReview.objects.none()
        product = get_object_or_404(self._visible_products(), pk=pk)
        self.check_object_permissions(self.request, product)
        # ``visible_to`` is the same rule ProductReviewViewSet applies —
        # shared rather than restated, because this action used to do
        # ``.all()`` and quietly published reviews an admin had rejected
        # as spam, plus reviews never approved, to anonymous callers.
        #
        # ``for_list`` carries every relation the review serializer
        # reads (user, translations, the product brief with its main
        # image) so the page costs the same queries at any size.
        return (
            ProductReview.objects.for_list()
            .filter(product=product)
            .visible_to(self.request.user)
        )

    @property
    def filterset_class(self):
        return self.get_filterset_class()

    @action(
        detail=True,
        methods=["POST"],
        throttle_classes=[ViewCountThrottle],
    )
    def update_view_count(self, request, pk=None):
        # One atomic UPDATE through the visibility-scoped queryset: a
        # product this caller may not see counts nothing and is a 404, as
        # on the detail route. Nothing is loaded or sent back; no caller
        # reads it.
        counted = (
            self.get_queryset()
            .filter(pk=pk)
            .update(view_count=F("view_count") + 1)
        )
        if not counted:
            raise NotFound
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["GET"])
    def feed(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    @action(
        detail=True,
        methods=["GET"],
    )
    def reviews(self, request, pk=None):
        # Through ``filter_queryset`` so the ordering backend runs — a
        # hand-built queryset skipped it, so ``?ordering=`` was silently
        # ignored here.
        # See ``_reviews_queryset`` for the product scoping.
        reviews = self.filter_queryset(self.get_queryset())

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            reviews, request, serializer_class=response_serializer_class
        )

    @action(
        detail=True,
        methods=["GET"],
        pagination_class=None,
    )
    def images(self, request, pk=None):
        product = get_object_or_404(Product, pk=pk)
        # ``for_detail`` prefetches the image and product translations the
        # serializer reads and orders by ``sort_order``: one query each,
        # however many images the product has.
        images = ProductImage.objects.for_detail().filter(product=product)

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            images, many=True, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=["GET"],
        pagination_class=None,
    )
    def tags(self, request, pk=None):
        product = get_object_or_404(Product, pk=pk)
        # Prefetch tags with translations to avoid N+1 queries
        tags = [
            tagged_item.tag
            for tagged_item in product.tags.select_related(
                "tag"
            ).prefetch_related("tag__translations")
        ]

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            tags, many=True, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=["GET"],
        url_path="price-history",
        pagination_class=None,
    )
    def price_history(self, request, pk=None):
        # Scoped like the detail route: soft-deleted and unreleased
        # products are unreachable for anyone but store staff.
        products = Product.objects.exclude_deleted()
        if not is_store_staff(request.user):
            products = products.active()
        product = get_object_or_404(products, pk=pk)

        payload = {
            "currency": settings.DEFAULT_CURRENCY,
            "spells": product.price_spells.order_by("valid_from"),
        }
        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            payload, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=["GET"],
        pagination_class=None,
    )
    def variants(self, request, pk=None):
        product = get_object_or_404(Product, pk=pk)

        # Sibling variants share a variant_group. An ungrouped product is its
        # own (single) variant. Only active, non-deleted siblings are surfaced
        # to the storefront so dead colours never render as selectable cards.
        if product.variant_group_id is None:
            siblings_qs = Product.objects.filter(pk=product.pk)
        else:
            siblings_qs = Product.objects.active().filter(
                variant_group_id=product.variant_group_id
            )

        siblings = list(
            siblings_qs.with_translations()
            .with_category()  # select_related vat → final_price has no N+1
            .with_main_image()
            .with_product_attributes()
            .order_by("id")
        )

        payload = {
            "axes": self._build_variant_axes(siblings),
            "variants": siblings,
        }

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            payload, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @staticmethod
    def _build_variant_axes(siblings):
        """Collect the distinct variant axes (``is_variant`` attributes) and
        their values present across ``siblings``, ordered by ``sort_order``.

        Operates entirely over the prefetched ``product_attributes`` — no extra
        queries.
        """
        axes: dict[int, dict] = {}
        for product in siblings:
            for pa in product.product_attributes.all():
                attribute = pa.attribute_value.attribute
                if not attribute.is_variant:
                    continue
                axis = axes.setdefault(
                    attribute.id,
                    {
                        "id": attribute.id,
                        "name": attribute.safe_translation_getter(
                            "name", any_language=True
                        )
                        or "",
                        "schema_property": attribute.schema_property,
                        "sort_order": attribute.sort_order or 0,
                        "_values": {},
                    },
                )
                value = pa.attribute_value
                axis["_values"].setdefault(
                    value.id,
                    {
                        "id": value.id,
                        "value": value.safe_translation_getter(
                            "value", any_language=True
                        )
                        or "",
                        "sort_order": value.sort_order or 0,
                    },
                )

        ordered = sorted(
            axes.values(), key=lambda a: (a["sort_order"], a["id"])
        )
        for axis in ordered:
            axis["values"] = sorted(
                axis.pop("_values").values(),
                key=lambda v: (v["sort_order"], v["id"]),
            )
            axis.pop("sort_order", None)
        return ordered
