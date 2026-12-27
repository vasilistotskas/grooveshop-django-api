from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_view,
)
from rest_framework import serializers, status
from rest_framework.decorators import (
    action,
)
from rest_framework.exceptions import NotFound
from rest_framework.generics import GenericAPIView
from rest_framework.metadata import SimpleMetadata
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet, ViewSetMixin

from core.api.action_config import SerializersConfig
from core.models import lock_ordering_before
from core.pagination.cursor import CursorPaginator
from core.pagination.limit_offset import LimitOffsetPaginator
from core.pagination.page_number import PageNumberPaginator
from core.utils.views import TranslationsProcessingMixin

default_language = settings.PARLER_DEFAULT_LANGUAGE_CODE
available_languages = [
    lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
]

LANGUAGE_PARAMETER = OpenApiParameter(
    name="language_code",
    description=_("Language code for translations (%s)")
    % ", ".join(available_languages),
    required=False,
    type=str,
    enum=available_languages,
    default=default_language,
)

PAGINATION_TYPE_PARAMETER = OpenApiParameter(
    name="pagination_type",
    description=_("Pagination strategy type"),
    required=False,
    type=str,
    enum=["pageNumber", "cursor", "limitOffset"],
    default="pageNumber",
)

PAGE_SIZE_PARAMETER = OpenApiParameter(
    name="page_size",
    description=_("Number of results to return per page"),
    required=False,
    type=int,
    default=20,
)

CURSOR_PARAMETER = OpenApiParameter(
    name="cursor",
    description=_("Cursor for pagination"),
    required=False,
    type=str,
)


class RequestResponseSerializerMixin(GenericAPIView):
    action: str | None = None
    default_actions = [
        "list",
        "retrieve",
        "create",
        "update",
        "partial_update",
        "destroy",
    ]
    serializers_config: SerializersConfig = {}

    def get_serializer_class(self):
        """
        Return the serializer class for this action.

        Prioritizes response serializers since they're more commonly needed
        for general serialization tasks.
        """
        has_explicit_serializer_class = (
            hasattr(self, "serializer_class")
            and self.serializer_class is not None
        )

        current_action = getattr(self, "action", None)
        if not current_action:
            if has_explicit_serializer_class:
                return self.serializer_class
            raise ImproperlyConfigured(
                f"No action defined for {self.__class__.__name__} and no default serializer_class. "
                "Ensure the view has a valid action or define serializer_class."
            )

        if current_action == "metadata":
            return self._metadata_serializer_class()

        cfg = self.serializers_config.get(current_action)
        if cfg:
            if cfg.response is not None:
                return cfg.response
            if cfg.request is not None:
                return cfg.request

        if has_explicit_serializer_class:
            return self.serializer_class

        raise ImproperlyConfigured(
            f"No serializer found for action '{current_action}' and no default serializer defined. "
            f"Define {self.__class__.__name__}.serializers_config['{current_action}'] or set {self.__class__.__name__}.serializer_class, "
            f"or override {self.__class__.__name__}.get_serializer_class()."
        )

    # OPTIONS. ``ViewSetMixin.initialize_request`` sets ``action`` to
    # "metadata", which is never a key in ``serializers_config`` — so
    # the lookup below fell through to ``ImproperlyConfigured`` and every
    # route this base class serves answered **500** to an authenticated
    # OPTIONS request. Anonymous callers saw a clean 200 because DRF's
    # permission check on the cloned request fails first and is caught,
    # which is why CORS preflights never surfaced it.
    #
    # ``SimpleMetadata.determine_actions`` clones the request once per
    # writable method and calls ``view.get_serializer()`` OUTSIDE its
    # ``try``, so the cloned method is what the caller is really asking
    # about — and answering with that method's WRITE serializer is what
    # OPTIONS is for: the fields you may send.
    _METADATA_METHOD_ACTIONS = {
        "POST": "create",
        "PUT": "update",
        "PATCH": "partial_update",
    }

    def _metadata_serializer_class(self):
        """The serializer OPTIONS should describe. Never raises.

        A 500 is never the right answer to OPTIONS: it is a discovery
        request, and a viewset with nothing writable simply has no
        fields to report.
        """
        method = getattr(getattr(self, "request", None), "method", None)
        candidates = [
            self._METADATA_METHOD_ACTIONS.get(method),
            "create",
            "update",
            "retrieve",
            "list",
        ]
        for candidate in candidates:
            cfg = self.serializers_config.get(candidate) if candidate else None
            if cfg is None:
                continue
            if cfg.request is not None:
                return cfg.request
            if cfg.response is not None:
                return cfg.response

        if (
            hasattr(self, "serializer_class")
            and self.serializer_class is not None
        ):
            return self.serializer_class

        return serializers.Serializer

    def get_request_serializer(self, *args, **kwargs):
        """
        Get the serializer CLASS for request data validation.
        Returns a class, not an instance.
        """
        cfg = self.serializers_config.get(self.action) if self.action else None
        if cfg and cfg.request is not None:
            return cfg.request
        return self.get_serializer_class()

    def get_response_serializer(self, *args, **kwargs):
        """
        Get the serializer CLASS for response data formatting.
        Returns a class, not an instance.
        """
        cfg = self.serializers_config.get(self.action) if self.action else None
        if cfg and cfg.response is not None:
            return cfg.response
        return self.get_serializer_class()

    def get_serializer_for_schema(self, action_name=None):
        """
        Get serializer classes for OpenAPI schema generation.
        Returns a dict with 'request' and 'response' keys containing classes.
        """
        if action_name is None:
            action_name = self.action

        original_action = self.action
        self.action = action_name

        try:
            request_serializer_class = None
            response_serializer_class = None

            cfg = (
                self.serializers_config.get(action_name)
                if action_name
                else None
            )
            if cfg:
                request_serializer_class = cfg.request
                response_serializer_class = cfg.response

            fallback_class = None
            try:
                fallback_class = self.get_serializer_class()
            except ImproperlyConfigured:
                pass

            if request_serializer_class is None:
                request_serializer_class = fallback_class
            if response_serializer_class is None:
                response_serializer_class = fallback_class

            if (
                request_serializer_class is None
                and response_serializer_class is None
            ):
                raise ImproperlyConfigured(
                    f"No serializers found for action '{action_name}' in {self.__class__.__name__}. "
                    "Define serializers_config or serializer_class."
                )

            return {
                "request": request_serializer_class,
                "response": response_serializer_class,
            }
        finally:
            self.action = original_action

    def get_serializer_context(self):
        """
        Extra context provided to the serializer class.
        """
        return {
            **super().get_serializer_context(),
            "action": self.action,
            "view": self,
        }


class Metadata(SimpleMetadata):
    def determine_metadata(self, request, view):
        metadata = super().determine_metadata(request, view)
        metadata["filterset_fields"] = getattr(view, "filterset_fields", [])
        metadata["ordering_fields"] = getattr(view, "ordering_fields", [])
        metadata["ordering"] = getattr(view, "ordering", [])
        metadata["search_fields"] = getattr(view, "search_fields", [])
        return metadata


class PaginationModelViewSet(ModelViewSet):
    #: The actions that honour ``?pagination=false`` with the whole list.
    #: Only for a short list a client needs in full; document the parameter
    #: on that operation with ``PAGINATION_PARAMETER``.
    unpaginated_actions: frozenset[str] = frozenset()

    @property
    def paginator(self):
        if not hasattr(self, "_paginator"):
            if self.pagination_class is None:
                self._paginator = None
            else:
                pagination_type = self.request.query_params.get(
                    "pagination_type", "pageNumber"
                ).lower()
                paginator_mapping = {
                    "pagenumber": PageNumberPaginator,
                    "page_number": PageNumberPaginator,
                    "limitoffset": LimitOffsetPaginator,
                    "limit_offset": LimitOffsetPaginator,
                    "cursor": CursorPaginator,
                }
                self._paginator = paginator_mapping.get(
                    pagination_type, PageNumberPaginator
                )()

        return self._paginator

    def paginate_and_serialize(
        self, queryset, request, many=True, serializer_class=None
    ):
        pagination_param = request.query_params.get(
            "pagination", "true"
        ).lower()

        if serializer_class is None:
            serializer_class = self.get_serializer_class()

        if serializer_class is None and hasattr(
            self, "get_response_serializer"
        ):
            serializer_class = self.get_response_serializer()

        # The whole queryset in one response only where a view opts in for
        # this action (a short, bounded list a client needs in full).
        # Everywhere else the parameter is ignored: it bypassed the
        # paginator's max page size on every list, the public product list
        # included.
        if (
            pagination_param == "false"
            and getattr(self, "action", None) in self.unpaginated_actions
        ):
            serializer = serializer_class(
                queryset, many=many, context=self.get_serializer_context()
            )
            return Response(serializer.data, status=status.HTTP_200_OK)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = serializer_class(
                page, many=many, context=self.get_serializer_context()
            )
            return self.get_paginated_response(serializer.data)

        serializer = serializer_class(
            queryset, many=many, context=self.get_serializer_context()
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class TranslationsModelViewSet(TranslationsProcessingMixin, ModelViewSet):
    def get_serializer_context(self):
        return {
            **super().get_serializer_context(),
            # Only one the caller named. Without it the content is in the
            # request's language (``RequestLanguageMiddleware``).
            "language_code": self.request.query_params.get("language_code")
            or None,
        }

    def create(self, request, *args, **kwargs):
        request = self.process_translations_data(request)
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        request = self.process_translations_data(request)
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        return super().partial_update(request, *args, **kwargs)


# Apply an extra action's ``@action(...)`` arguments when the view is
# wired by hand, as DRF's router does.
#
# The URL confs call ``ViewSet.as_view({"post": "create_checkout_session"})``
# directly, and only the router merges the action's decorator
# arguments (``throttle_classes``, ``permission_classes``,
# ``pagination_class``, ``queryset``, ...) into the view it builds
# (``SimpleRouter.get_routes``: ``initkwargs.update(action.kwargs)``).
# Without this, every one of them was silently ignored. CRUD methods
# carry no such arguments, so only ``@action`` functions (``mapping``)
# contribute, and an explicit ``as_view`` keyword still wins.
#
# One route may map several actions (``POST``/``DELETE`` on
# ``cart/coupon``). They must agree on everything that changes
# behaviour; the per-action presentation (``name``, ``description``,
# drf-spectacular's ``schema``) cannot describe both, so it is left to
# each function's own annotations.
#
# A comment, not a docstring: drf-spectacular describes an operation
# with the first docstring in the view's MRO (``plumbing.get_doc``), so
# a docstring here became the public description of every hand-wired
# viewset that has none of its own.
class RouterActionOverridesMixin(ViewSetMixin):
    PRESENTATION_KWARGS = frozenset({"name", "description", "schema"})

    @classmethod
    def as_view(cls, actions=None, **initkwargs):
        declared = [
            action.kwargs
            for name in dict.fromkeys((actions or {}).values())
            if hasattr(action := getattr(cls, name, None), "mapping")
        ]
        merged: dict = {}
        for key in {key for kwargs in declared for key in kwargs}:
            values = [kwargs[key] for kwargs in declared if key in kwargs]
            if len(values) == len(declared) and all(
                value == values[0] for value in values
            ):
                merged[key] = values[0]
            elif key not in cls.PRESENTATION_KWARGS:
                raise ImproperlyConfigured(
                    f"{cls.__name__} routes {sorted((actions or {}).values())} "
                    f"through one view but they disagree on {key!r}."
                )
        return super().as_view(actions, **{**merged, **initkwargs})


class LockObjectForUpdateMixin(GenericAPIView):
    """Row-lock the row a write action addresses before it is read.

    A write action (an ``update`` override, or a custom action that changes
    the row or its relations, such as a like) reads its row with
    :meth:`get_object_for_update` inside its own transaction. A concurrent
    write to the same row then waits for it: a full-row save cannot
    overwrite a write that committed after the read, and a check followed
    by a write runs once.
    """

    # Lock the addressed row with a bare primary-table query before
    # ``get_object()`` reads it:
    # - PostgreSQL refuses ``FOR UPDATE`` with ``GROUP BY`` or ``DISTINCT``,
    #   and the Order, ProductCategory, Attribute, AttributeValue,
    #   SubscriptionTopic and ProductCategoryImage querysets have them.
    # - A caller without access holds the lock only until ``get_object()``
    #   raises 403/404 and the transaction rolls back.
    def get_object_for_update(self):
        """What this write action addresses, read once its row is locked.

        A lock query that matched no row locked nothing, and a row committed
        since would be read unlocked: then the row ``get_object()`` resolved
        is locked by its primary key and read again."""
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        if self._lock_rows(self.lookup_field, self.kwargs[lookup_url_kwarg]):
            return self.get_object()
        instance = self.get_object()  # 404 when there is still no row
        self._lock_rows("pk", instance.pk)
        return self.get_object()

    def _lock_rows(self, field: str, value: object) -> bool:
        """Lock the rows whose *field* is *value*; whether any matched."""
        queryset = getattr(self, "queryset", None)
        model = (
            queryset if queryset is not None else self.get_queryset()
        ).model
        try:
            rows = model._base_manager.filter(**{field: value})
            lock_ordering_before(rows)
            return bool(
                list(
                    rows.select_for_update(no_key=True).values_list(
                        "pk", flat=True
                    )
                )
            )
        except ValueError, TypeError, DjangoValidationError:
            return False  # malformed key: get_object answers 404


@extend_schema_view(
    list=extend_schema(
        parameters=[
            LANGUAGE_PARAMETER,
            PAGINATION_TYPE_PARAMETER,
            PAGE_SIZE_PARAMETER,
            CURSOR_PARAMETER,
        ]
    ),
    retrieve=extend_schema(parameters=[LANGUAGE_PARAMETER]),
    create=extend_schema(parameters=[LANGUAGE_PARAMETER]),
    update=extend_schema(parameters=[LANGUAGE_PARAMETER]),
    partial_update=extend_schema(parameters=[LANGUAGE_PARAMETER]),
)
class BaseModelViewSet(
    LockObjectForUpdateMixin,
    RouterActionOverridesMixin,
    RequestResponseSerializerMixin,
    TranslationsModelViewSet,
    PaginationModelViewSet,
):
    metadata_class = Metadata

    def create(self, request, *args, **kwargs):
        with transaction.atomic():
            req_serializer = self.get_request_serializer()
            request_serializer = req_serializer(
                data=request.data, context=self.get_serializer_context()
            )
            request_serializer.is_valid(raise_exception=True)
            self.perform_create(request_serializer)

            response_serializer_class = self.get_response_serializer()
            response_serializer = response_serializer_class(
                request_serializer.instance,
                context=self.get_serializer_context(),
            )

            headers = self.get_success_headers(response_serializer.data)
            return Response(
                response_serializer.data,
                status=status.HTTP_201_CREATED,
                headers=headers,
            )

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        with transaction.atomic():
            instance = self.get_object_for_update()
            req_serializer = self.get_request_serializer()
            request_serializer = req_serializer(
                instance,
                data=request.data,
                partial=partial,
                context=self.get_serializer_context(),
            )
            request_serializer.is_valid(raise_exception=True)
            self.perform_update(request_serializer)

            if getattr(instance, "_prefetched_objects_cache", None):
                instance._prefetched_objects_cache = {}

            response_serializer_class = self.get_response_serializer()
            response_serializer = response_serializer_class(
                request_serializer.instance,
                context=self.get_serializer_context(),
            )
            return Response(response_serializer.data)

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            instance, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        response_serializer_class = self.get_response_serializer()

        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=False, methods=["GET"])
    def api_schema(self, request, *args, **kwargs):
        meta = Metadata()
        data = meta.determine_metadata(request, self)
        return Response(data)

    def perform_destroy(self, instance):
        """Another request may have deleted it since it was read."""
        deleted, _each = instance.delete()
        if not deleted:
            raise NotFound
