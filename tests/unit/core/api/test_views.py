from unittest.mock import Mock, patch

from amqp.exceptions import AccessRefused
from django.test import RequestFactory, TestCase
from django.urls import reverse
from kombu.exceptions import OperationalError as BrokerOperationalError
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIClient

from core.api.views import (
    BaseModelViewSet,
    Metadata,
    PaginationModelViewSet,
)
from core.pagination.cursor import CursorPaginator
from core.pagination.limit_offset import LimitOffsetPaginator
from core.pagination.page_number import PageNumberPaginator
from product.serializers.product import ProductSerializer


class PaginationModelViewSetTestCase(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.viewset = PaginationModelViewSet()

    def test_default_paginator_pageNumber(self):
        request = self.factory.get("/api/test/")
        django_request = Request(request)
        self.viewset.request = django_request

        paginator = self.viewset.paginator
        self.assertIsInstance(paginator, PageNumberPaginator)

    def test_cursor_paginator(self):
        request = self.factory.get("/api/test/?pagination_type=cursor")
        django_request = Request(request)
        self.viewset.request = django_request

        paginator = self.viewset.paginator
        self.assertIsInstance(paginator, CursorPaginator)

    def test_limit_offset_paginator(self):
        request = self.factory.get("/api/test/?pagination_type=limitOffset")
        django_request = Request(request)
        self.viewset.request = django_request

        paginator = self.viewset.paginator
        self.assertIsInstance(paginator, LimitOffsetPaginator)

    def test_invalid_pagination_type_falls_back_to_default(self):
        request = self.factory.get("/api/test/?pagination_type=invalid")
        django_request = Request(request)
        self.viewset.request = django_request

        paginator = self.viewset.paginator
        self.assertIsInstance(paginator, PageNumberPaginator)

    def test_pagination_type_case_insensitive(self):
        test_cases = [
            ("CURSOR", CursorPaginator),
            ("cursor", CursorPaginator),
            ("Cursor", CursorPaginator),
            ("PAGENUMBER", PageNumberPaginator),
            ("pageNumber", PageNumberPaginator),
            ("LIMITOFFSET", LimitOffsetPaginator),
            ("limitOffset", LimitOffsetPaginator),
        ]

        for pagination_type, expected_class in test_cases:
            with self.subTest(pagination_type=pagination_type):
                request = self.factory.get(
                    f"/api/test/?pagination_type={pagination_type}"
                )
                django_request = Request(request)
                self.viewset.request = django_request

                if hasattr(self.viewset, "_paginator"):
                    delattr(self.viewset, "_paginator")

                paginator = self.viewset.paginator
                self.assertIsInstance(paginator, expected_class)

    @patch.object(PaginationModelViewSet, "get_serializer_class")
    @patch.object(PaginationModelViewSet, "get_serializer_context")
    @patch.object(PaginationModelViewSet, "paginate_queryset")
    @patch.object(PaginationModelViewSet, "get_paginated_response")
    def test_paginate_and_serialize_with_pagination(
        self,
        mock_get_paginated_response,
        mock_paginate_queryset,
        mock_get_context,
        mock_get_serializer_class,
    ):
        mock_serializer_class = Mock()
        mock_serializer_instance = Mock()
        mock_serializer_instance.data = [{"id": 1}, {"id": 2}]
        mock_serializer_class.return_value = mock_serializer_instance
        mock_get_serializer_class.return_value = mock_serializer_class
        mock_get_context.return_value = {}
        mock_queryset = Mock()
        mock_page = [{"id": 1}, {"id": 2}]
        mock_paginate_queryset.return_value = mock_page
        mock_get_paginated_response.return_value = Mock(
            data={"results": mock_page}
        )

        request = self.factory.get("/api/test/")
        django_request = Request(request)

        self.viewset.paginate_and_serialize(mock_queryset, django_request)

        mock_paginate_queryset.assert_called_once_with(mock_queryset)
        mock_get_paginated_response.assert_called_once()

    @patch.object(PaginationModelViewSet, "get_serializer_class")
    @patch.object(PaginationModelViewSet, "get_serializer_context")
    def test_paginate_and_serialize_pagination_disabled(
        self, mock_get_context, mock_get_serializer_class
    ):
        mock_serializer_class = Mock()
        mock_serializer_instance = Mock()
        mock_serializer_instance.data = [{"id": 1}, {"id": 2}]
        mock_serializer_class.return_value = mock_serializer_instance
        mock_get_serializer_class.return_value = mock_serializer_class
        mock_get_context.return_value = {}

        request = self.factory.get("/api/test/?pagination=false")
        django_request = Request(request)
        mock_queryset = Mock()
        # Only an action the view opts in returns the whole list.
        self.viewset.action = "list"
        self.viewset.unpaginated_actions = frozenset({"list"})

        result = self.viewset.paginate_and_serialize(
            mock_queryset, django_request
        )

        self.assertEqual(result.status_code, status.HTTP_200_OK)
        self.assertEqual(result.data, [{"id": 1}, {"id": 2}])

    @patch.object(PaginationModelViewSet, "get_paginated_response")
    @patch.object(PaginationModelViewSet, "paginate_queryset")
    @patch.object(PaginationModelViewSet, "get_serializer_class")
    @patch.object(PaginationModelViewSet, "get_serializer_context")
    def test_pagination_false_is_ignored_where_the_view_has_not_opted_in(
        self,
        mock_get_context,
        mock_get_serializer_class,
        mock_paginate_queryset,
        mock_get_paginated_response,
    ):
        mock_serializer_class = Mock()
        mock_serializer_class.return_value.data = [{"id": 1}]
        mock_get_serializer_class.return_value = mock_serializer_class
        mock_get_context.return_value = {}
        mock_paginate_queryset.return_value = ["one row"]
        mock_get_paginated_response.return_value = "the paginated envelope"
        django_request = Request(
            self.factory.get("/api/test/?pagination=false")
        )
        self.viewset.action = "list"

        result = self.viewset.paginate_and_serialize(Mock(), django_request)

        assert result == "the paginated envelope"
        mock_paginate_queryset.assert_called_once()


class BaseModelViewSetTestCase(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.viewset = BaseModelViewSet()
        self.viewset.get_serializer_class = Mock(return_value=ProductSerializer)

    def test_metadata_class_configuration(self):
        self.assertEqual(self.viewset.metadata_class, Metadata)

    def test_get_response_serializer_class_default(self):
        result = self.viewset.get_response_serializer()
        self.assertEqual(result, ProductSerializer)

    def test_get_request_serializer_class_default(self):
        result = self.viewset.get_request_serializer()
        self.assertEqual(result, ProductSerializer)

    @patch.object(BaseModelViewSet, "filter_queryset")
    @patch.object(BaseModelViewSet, "get_queryset")
    @patch.object(BaseModelViewSet, "paginate_and_serialize")
    def test_list_method(
        self, mock_paginate, mock_get_queryset, mock_filter_queryset
    ):
        mock_queryset = Mock()
        mock_filtered_queryset = Mock()
        mock_get_queryset.return_value = mock_queryset
        mock_filter_queryset.return_value = mock_filtered_queryset
        mock_paginate.return_value = Mock()

        request = self.factory.get("/api/test/")
        django_request = Request(request)

        self.viewset.list(django_request)

        mock_get_queryset.assert_called_once()
        mock_filter_queryset.assert_called_once_with(mock_queryset)
        mock_paginate.assert_called_once_with(
            mock_filtered_queryset,
            django_request,
            serializer_class=ProductSerializer,
        )

    @patch("core.api.views.Metadata")
    def test_api_schema_action(self, mock_metadata_class):
        mock_meta_instance = Mock()
        mock_meta_data = {"test": "data"}
        mock_meta_instance.determine_metadata.return_value = mock_meta_data
        mock_metadata_class.return_value = mock_meta_instance

        request = self.factory.get("/api/test/api_schema/")
        django_request = Request(request)

        response = self.viewset.api_schema(django_request)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, mock_meta_data)


class HealthLiveViewTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse("api-health-live")

    def test_returns_ok_without_authentication(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # HealthProbeMiddleware answers ahead of tenant resolution with
        # a plain JsonResponse — same body contract as the DRF view.
        self.assertEqual(response.json(), {"status": "ok"})

    def test_does_not_touch_backing_services(self):
        # Liveness must never call the DB/Redis/Celery health paths, so a
        # downed dependency can never fail the probe and restart the pod.
        with (
            patch("core.api.health_api.connection.cursor") as db_cursor,
            patch("core.api.health_api.Redis.from_url") as redis_from_url,
            patch("core.api.health_api.celery_app.control.ping") as celery_ping,
        ):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        db_cursor.assert_not_called()
        redis_from_url.assert_not_called()
        celery_ping.assert_not_called()


class HealthCheckViewTestCase(TestCase):
    """``/api/v1/health`` reports each service as a boolean.

    A broker failure is not a ``CeleryError``: a ping on a connection the
    broker dropped raised ``ConnectionResetError``, a ping with the broker
    down raises kombu's ``OperationalError``, and both answered 500.
    """

    def setUp(self):
        self.client = APIClient()
        self.url = reverse("api-health")

    def _get(self, ping):
        with (
            patch("core.api.health_api.Redis.from_url"),
            patch("core.api.health_api.celery_app.control.ping", ping),
        ):
            return self.client.get(self.url)

    def test_a_broker_failure_reports_celery_as_down(self):
        failures = (
            ConnectionResetError(104, "Connection reset by peer"),
            BrokerOperationalError("[Errno 111] Connection refused"),
            TimeoutError("timed out"),
            AccessRefused("Login was refused"),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                response = self._get(Mock(side_effect=failure))

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    response.json(),
                    {"database": True, "redis": True, "celery": False},
                )

    def test_a_worker_reply_reports_celery_as_up(self):
        response = self._get(Mock(return_value=[{"worker@a": {"ok": "pong"}}]))

        self.assertEqual(response.json()["celery"], True)

    def test_the_ping_returns_on_the_first_worker_reply(self):
        # Without `limit`, Celery's broadcast collects replies until the
        # timeout passes: the endpoint took the full 3 s whenever workers
        # answered at once. The timeout stays the bound when none answers.
        ping = Mock(return_value=[{"worker@a": {"ok": "pong"}}])

        self._get(ping)

        ping.assert_called_once_with(timeout=3, limit=1)

    def test_a_programming_error_is_not_reported_as_an_outage(self):
        with self.assertRaises(TypeError):
            self._get(Mock(side_effect=TypeError("bad call")))


class MetadataTestCase(TestCase):
    def setUp(self):
        self.metadata = Metadata()
        self.factory = RequestFactory()
