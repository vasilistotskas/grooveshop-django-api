from unittest.mock import Mock

from django.test import TestCase

from product.filters.product import ProductFilter
from product.serializers.image import ProductImageSerializer
from product.serializers.product import (
    ProductCardSerializer,
    ProductFeedSerializer,
    ProductRetrieveSerializer,
    ProductWriteSerializer,
)
from product.serializers.review import ProductReviewSerializer
from product.views.product import ProductViewSet
from tag.serializers import TagSerializer


class ProductViewSetTestCase(TestCase):
    def setUp(self):
        self.viewset = ProductViewSet()

        self.mock_request = Mock()
        self.mock_request.query_params.get.return_value = None
        self.mock_request.user.is_authenticated = False
        self.viewset.request = self.mock_request

        mock_queryset = Mock()
        mock_queryset.with_all_annotations.return_value = mock_queryset
        self.viewset.get_queryset = Mock(return_value=mock_queryset)

    def test_list_action_serializer(self):
        self.viewset.action = "list"
        serializer_class = self.viewset.get_serializer_class()
        self.assertEqual(serializer_class, ProductCardSerializer)

    def test_retrieve_action_serializer(self):
        self.viewset.action = "retrieve"
        serializer_class = self.viewset.get_serializer_class()
        self.assertEqual(serializer_class, ProductRetrieveSerializer)

    def test_update_action_serializer(self):
        self.viewset.action = "update"
        serializer_class = self.viewset.get_serializer_class()
        self.assertEqual(serializer_class, ProductRetrieveSerializer)

    def test_request_serializer_class(self):
        self.viewset.action = "create"
        request_serializer = self.viewset.get_request_serializer()
        self.assertEqual(request_serializer, ProductWriteSerializer)

    def test_response_serializer_class(self):
        self.viewset.action = "create"
        response_serializer = self.viewset.get_response_serializer()
        self.assertEqual(response_serializer, ProductRetrieveSerializer)

        self.viewset.action = "update"
        response_serializer = self.viewset.get_response_serializer()
        self.assertEqual(response_serializer, ProductRetrieveSerializer)

    def test_custom_action_serializers(self):
        self.viewset.action = "reviews"
        serializer_class = self.viewset.get_serializer_class()
        self.assertIsNotNone(serializer_class)

        self.viewset.action = "images"
        serializer_class = self.viewset.get_serializer_class()
        self.assertIsNotNone(serializer_class)

        self.viewset.action = "tags"
        serializer_class = self.viewset.get_serializer_class()
        self.assertIsNotNone(serializer_class)

    def test_get_serializer_for_schema(self):
        schema_info = self.viewset.get_serializer_for_schema("create")
        self.assertEqual(schema_info["request"], ProductWriteSerializer)
        self.assertEqual(schema_info["response"], ProductRetrieveSerializer)

        schema_info = self.viewset.get_serializer_for_schema("list")
        self.assertEqual(schema_info["request"], ProductCardSerializer)
        self.assertEqual(schema_info["response"], ProductCardSerializer)

        original_action = self.viewset.action
        self.viewset.get_serializer_for_schema("create")
        self.assertEqual(self.viewset.action, original_action)

    def test_ordering_fields_configuration(self):
        expected_fields = [
            "price",
            "effective_price",
            "created_at",
            "active",
            "availability_priority",
            "view_count",
            "stock",
            # The storefront's product rails sort on these. A field the
            # viewset does not declare is DROPPED in silence, so a rail
            # would render the default order under a heading promising
            # "biggest discount" or "best rated".
            "likes_count",
            "review_average",
            "discount_percent",
            "announced_discount_percent",
        ]
        self.assertEqual(
            set(self.viewset.ordering_fields), set(expected_fields)
        )

    def test_search_fields_configuration(self):
        expected_fields = [
            "translations__name",
            "translations__description",
            "slug",
        ]
        self.assertEqual(set(self.viewset.search_fields), set(expected_fields))

    def test_default_ordering(self):
        self.assertEqual(
            self.viewset.ordering, ["-availability_priority", "id"]
        )

    def test_filterset_class_configuration(self):
        self.assertEqual(self.viewset.filterset_class, ProductFilter)

    def test_response_serializers_configuration(self):
        expected_responses = {
            "create": ProductRetrieveSerializer,
            "list": ProductCardSerializer,
            "feed": ProductFeedSerializer,
            "retrieve": ProductRetrieveSerializer,
            "update": ProductRetrieveSerializer,
            "partial_update": ProductRetrieveSerializer,
            "reviews": ProductReviewSerializer,
            "images": ProductImageSerializer,
            "tags": TagSerializer,
        }
        for action, expected_serializer in expected_responses.items():
            cfg = self.viewset.serializers_config.get(action)
            self.assertIsNotNone(
                cfg,
                f"Action '{action}' should have a serializers_config entry",
            )
            self.assertEqual(
                cfg.response,
                expected_serializer,
                f"Action '{action}' should use {expected_serializer.__name__}",
            )

    def test_update_view_count_answers_an_empty_204(self):
        cfg = self.viewset.serializers_config["update_view_count"]

        self.assertIsNone(cfg.response)
        self.assertEqual(cfg.responses, {204: None})

    def test_queryset_optimization(self):
        queryset = self.viewset.get_queryset()
        self.assertIsNotNone(queryset)
