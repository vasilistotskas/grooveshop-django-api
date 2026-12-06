"""Staff and AI-app retrieval endpoints for the store brain."""

from __future__ import annotations

from django.conf import settings
from django.utils.translation import gettext as _
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
)
from rest_framework.request import Request
from rest_framework.response import Response

from agent.staff_auth import AgentBuilderAccess
from builder import brain, references
from builder.errors import InvalidBrainSearch, InvalidReviewSummary
from builder.localization import (
    LOCALE_PARAM,
    requested_locale,
)
from builder.models import ReferenceKind
from builder.schema import (
    LOCALE_OPENAPI_PARAMETER,
    NOT_FOUND,
    STORE_UNAVAILABLE,
    TAGS,
)
from builder.serializers import (
    BrainReviewSummarySerializer,
    BrainSearchResponseSerializer,
)
from builder.views.base import StaffView
from core.api.permissions import StoreStaffModelPermissions
from core.api.serializers import ErrorResponseSerializer
from core.utils.redaction import contains_contact_details
from tenant.features import feature_gates
from tenant.membership import bound_tenant


class BrainSearchView(StaffView):
    """One federated keyword search over the store's products, posts and pages."""

    @extend_schema(
        tags=TAGS,
        parameters=[
            OpenApiParameter(
                name="q",
                location=OpenApiParameter.QUERY,
                required=True,
                type=str,
                description=(
                    "Search query (at most 200 characters). Shorter than "
                    "`BUILDER_BRAIN_SEARCH_MIN_CHARS` answers empty results "
                    "without calling Meilisearch."
                ),
            ),
            OpenApiParameter(
                name="kinds",
                location=OpenApiParameter.QUERY,
                required=False,
                type=str,
                description=(
                    "Comma-separated kinds to search: "
                    + ", ".join(k.value for k in brain.BRAIN_KINDS)
                    + ". All when omitted; kinds whose feature is off are "
                    "omitted silently."
                ),
            ),
            LOCALE_OPENAPI_PARAMETER,
            OpenApiParameter(
                name="limit",
                location=OpenApiParameter.QUERY,
                required=False,
                type=int,
                description=(
                    "Maximum total hits (1 to `BUILDER_BRAIN_SEARCH_MAX_LIMIT`, "
                    "default 5)."
                ),
            ),
        ],
        responses={
            200: BrainSearchResponseSerializer,
            400: OpenApiResponse(ErrorResponseSerializer),
            **NOT_FOUND,
            **STORE_UNAVAILABLE,
        },
        description=(
            "One federated Meilisearch query over this store's own indexes "
            "(products, blog posts, released builder pages and content pages). "
            "Returns `ReferenceKind` refs a link setting accepts and drops "
            "stale hits whose record is no longer visible."
        ),
    )
    def get(self, request: Request) -> Response:
        q = self._query(request)
        kinds = self._kinds(request)
        limit = self._limit(request)
        locale = requested_locale(request)
        return Response(brain.search(q, kinds, locale, limit=limit))

    @staticmethod
    def _query(request: Request) -> str:
        raw = request.query_params.get("q")
        if raw is None:
            raise InvalidBrainSearch(
                _("q is required."),
                param="q",
            )
        q = raw.strip()
        if len(q) > brain.MAX_QUERY_CHARS:
            raise InvalidBrainSearch(
                _("q must be at most %(max)d characters.")
                % {"max": brain.MAX_QUERY_CHARS},
                param="q",
            )
        return q

    @staticmethod
    def _kinds(request: Request) -> list[ReferenceKind]:
        raw = request.query_params.get("kinds")
        if not raw:
            return list(brain.BRAIN_KINDS)
        allowed = {kind.value for kind in brain.BRAIN_KINDS}
        kinds: list[ReferenceKind] = []
        for part in raw.split(","):
            if part not in allowed:
                raise InvalidBrainSearch(
                    _("kinds must be a comma-separated list of: %(kinds)s.")
                    % {"kinds": ", ".join(k.value for k in brain.BRAIN_KINDS)},
                    param="kinds",
                )
            if (kind := ReferenceKind(part)) not in kinds:
                kinds.append(kind)
        return kinds

    @staticmethod
    def _limit(request: Request) -> int:
        raw = request.query_params.get("limit")
        if raw is None or raw == "":
            return brain.DEFAULT_SEARCH_LIMIT
        try:
            value = int(raw)
        except ValueError as exc:
            raise InvalidBrainSearch(
                _("limit must be an integer between 1 and %(max)d.")
                % {"max": settings.BUILDER_BRAIN_SEARCH_MAX_LIMIT},
                param="limit",
            ) from exc
        if not (1 <= value <= settings.BUILDER_BRAIN_SEARCH_MAX_LIMIT):
            raise InvalidBrainSearch(
                _("limit must be an integer between 1 and %(max)d.")
                % {"max": settings.BUILDER_BRAIN_SEARCH_MAX_LIMIT},
                param="limit",
            )
        return value


class BrainReviewsView(StaffView):
    """Approved, published review aggregates and redacted excerpts."""

    permission_classes = [
        AgentBuilderAccess,
        StoreStaffModelPermissions,
        *feature_gates("product_reviews"),
    ]

    @extend_schema(
        tags=TAGS,
        parameters=[
            OpenApiParameter(
                name="product",
                location=OpenApiParameter.QUERY,
                required=False,
                type=int,
                description="Optional positive product id to filter reviews.",
            ),
            OpenApiParameter(
                name="q",
                location=OpenApiParameter.QUERY,
                required=False,
                type=str,
                description=(
                    "Optional text the review comment contains "
                    "(2 to 200 characters). Phone numbers and email "
                    "addresses are refused."
                ),
            ),
            OpenApiParameter(
                name=LOCALE_PARAM,
                location=OpenApiParameter.QUERY,
                required=False,
                type=str,
                description=(
                    "Optional language code to filter review totals and "
                    "excerpts, one the store serves (otherwise `400 "
                    "invalid_review_summary`, `param: locale`). Omitted "
                    "means every language."
                ),
            ),
        ],
        responses={
            200: BrainReviewSummarySerializer,
            400: OpenApiResponse(ErrorResponseSerializer),
            **NOT_FOUND,
        },
        description=(
            "Count, average five-star rating, star distribution and up to "
            "`BUILDER_BRAIN_REVIEW_EXCERPTS` redacted excerpts from approved, "
            "published reviews of visible products. Carries no reviewer "
            "identity."
        ),
    )
    def get(self, request: Request) -> Response:
        product_id = self._product(request)
        q = self._query(request)
        locale = self._locale(request)
        return Response(
            brain.review_summary(product_id=product_id, q=q, locale=locale)
        )

    @staticmethod
    def _product(request: Request) -> int | None:
        raw = request.query_params.get("product")
        if raw is None or raw == "":
            return None
        try:
            value = int(raw)
        except ValueError as exc:
            raise InvalidReviewSummary(
                _("product must be a positive id."),
                param="product",
            ) from exc
        if not (0 < value <= references.MAX_ID):
            raise InvalidReviewSummary(
                _("product must be a positive id."),
                param="product",
            )
        return value

    @staticmethod
    def _query(request: Request) -> str | None:
        raw = request.query_params.get("q")
        if raw is None:
            return None
        q = raw.strip()
        if not (
            settings.BUILDER_BRAIN_SEARCH_MIN_CHARS
            <= len(q)
            <= brain.MAX_QUERY_CHARS
        ):
            raise InvalidReviewSummary(
                _("q must be between %(min)d and %(max)d characters.")
                % {
                    "min": settings.BUILDER_BRAIN_SEARCH_MIN_CHARS,
                    "max": brain.MAX_QUERY_CHARS,
                },
                param="q",
            )
        if contains_contact_details(q):
            raise InvalidReviewSummary(
                _("q cannot contain an email address or phone number."),
                param="q",
            )
        return q

    @staticmethod
    def _locale(request: Request) -> str | None:
        """The language to filter by, or None for every language.

        Here ``locale`` is a FILTER, not "the language to answer in", so
        ``resolve_locale``'s fall-back to the store's default language would
        be wrong: ``locale=de`` would return the store's default-language
        totals presented as German. A code the store does not serve has no
        reviews to count, so it is refused instead, naming the languages
        that do exist.
        """
        raw = request.query_params.get(LOCALE_PARAM)
        if raw is None or not raw.strip():
            return None
        code = raw.strip().lower()
        served = bound_tenant().served_locales
        if code not in served:
            raise InvalidReviewSummary(
                _("locale must be one of: %(served)s.")
                % {"served": ", ".join(served)},
                param=LOCALE_PARAM,
            )
        return code
