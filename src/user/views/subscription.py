import logging

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_view,
)
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
    crud_config,
)
from core.api.permissions import (
    IsOwnerOrAdmin,
    StoreStaffModelPermissions,
)
from core.api.serializers import DetailSerializer, ErrorResponseSerializer
from core.api.throttling import AnonIpRateThrottle, UserBudgetThrottle
from core.api.views import BaseModelViewSet
from core.client_ip import edge_client_ip
from core.utils.i18n import resolve_request_language
from core.utils.ids import parse_id
from tenant.celery import dispatch_on_commit
from tenant.permissions import IsNewsletterEnabled
from user import tasks
from user.filters.subscription import (
    SubscriptionTopicFilter,
    UserSubscriptionFilter,
)
from user.models.subscription import (
    ConfirmOutcome,
    NewsletterSubscribeStatus,
    SubscriptionTopic,
    UserSubscription,
)
from user.serializers.subscription import (
    BulkSubscriptionResultSerializer,
    BulkSubscriptionSerializer,
    NewsletterAvailabilitySerializer,
    NewsletterSubscribeResponseSerializer,
    NewsletterSubscribeSerializer,
    SubscriptionTopicDetailSerializer,
    SubscriptionTopicSerializer,
    SubscriptionTopicWriteSerializer,
    UserSubscriptionDetailSerializer,
    UserSubscriptionSerializer,
    UserSubscriptionWriteSerializer,
)
from user.services.subscription import (
    SubscribeOutcome,
    confirm_subscription,
    holds_active_newsletter_subscription,
    subscribe_account,
)
from user.throttles import NewsletterSubscribeThrottle

logger = logging.getLogger(__name__)

User = get_user_model()

subscription_topic_config: SerializersConfig = {
    **crud_config(
        list=SubscriptionTopicSerializer,
        detail=SubscriptionTopicDetailSerializer,
        write=SubscriptionTopicWriteSerializer,
    ),
    "my_subscriptions": ActionConfig(
        response=SubscriptionTopicSerializer,
        many=True,
        paginated=False,
        operation_id="getMySubscriptionTopics",
        summary=_("Get my subscriptions"),
        description=_(
            "Get the current user's subscribed and available subscription topics."
        ),
        tags=["Subscription Topics"],
        responses={
            200: {
                "type": "object",
                "properties": {
                    "subscribed": {
                        "type": "array",
                        "items": {
                            "$ref": "#/components/schemas/SubscriptionTopic"
                        },
                    },
                    "available": {
                        "type": "array",
                        "items": {
                            "$ref": "#/components/schemas/SubscriptionTopic"
                        },
                    },
                },
            },
        },
    ),
    "subscribe": ActionConfig(
        response=UserSubscriptionSerializer,
        operation_id="subscribeToTopic",
        summary=_("Subscribe to a topic"),
        description=_(
            "Subscribe the current user to a specific subscription topic."
        ),
        tags=["Subscription Topics"],
        responses={
            201: UserSubscriptionSerializer,
        },
    ),
    "unsubscribe": ActionConfig(
        response=DetailSerializer,
        operation_id="unsubscribeFromTopic",
        summary=_("Unsubscribe from a topic"),
        description=_(
            "Unsubscribe the current user from a specific subscription topic."
        ),
        tags=["Subscription Topics"],
    ),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=SubscriptionTopic,
        display_config={
            "tag": "Subscription Topics",
        },
        serializers_config=subscription_topic_config,
        error_serializer=ErrorResponseSerializer,
    )
)
class SubscriptionTopicViewSet(BaseModelViewSet):
    # A topic is the store's configuration: its staff read it as they write it.
    staff_actions = frozenset({"list", "retrieve"})
    queryset = SubscriptionTopic.objects.filter(is_active=True)
    serializers_config = subscription_topic_config
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        # Merchant feature gate always fires first (404 when
        # disabled). The token-based confirm/unsubscribe views below
        # are deliberately NOT gated: links in already-sent emails
        # must keep working after the feature is turned off.
        #
        # A topic is STORE configuration, not user data. `IsAuthenticated`
        # alone let any registered shopper POST, PUT, PATCH and DELETE
        # them — and `UserSubscription.topic` is `on_delete=CASCADE`, so
        # one DELETE took the store's entire subscriber list with it,
        # unrecoverably. `IsNewsletterEnabled` could not help: it is a
        # FEATURE gate that 404s when the merchant switches the feature
        # off and otherwise returns True, contributing no authorization.
        # Writes take the same predicate every other store-configuration
        # viewset uses.
        if self.action in ("create", "update", "partial_update", "destroy"):
            return [IsNewsletterEnabled(), StoreStaffModelPermissions()]
        return [IsNewsletterEnabled(), *super().get_permissions()]

    filterset_class = SubscriptionTopicFilter
    ordering_fields = ["category", "created_at", "updated_at", "slug"]
    ordering = ["category"]
    search_fields = ["translations__name", "translations__description", "slug"]

    def get_queryset(self):
        return (
            SubscriptionTopic.objects.for_list()
            .filter(is_active=True)
            .distinct()
        )

    @action(detail=False, methods=["GET"])
    def my_subscriptions(self, request):
        user = request.user

        subscribed_topics = SubscriptionTopic.objects.filter(
            subscribers__user=user,
            subscribers__status=UserSubscription.SubscriptionStatus.ACTIVE,
            is_active=True,
        ).distinct()

        available_topics = SubscriptionTopic.objects.filter(
            is_active=True
        ).exclude(id__in=subscribed_topics.values_list("id", flat=True))

        response_serializer_class = self.get_response_serializer()
        subscribed_data = response_serializer_class(
            subscribed_topics, many=True, context=self.get_serializer_context()
        ).data
        available_data = response_serializer_class(
            available_topics, many=True, context=self.get_serializer_context()
        ).data

        response_data = {
            "subscribed": subscribed_data,
            "available": available_data,
        }

        return Response(response_data)

    @action(detail=True, methods=["POST"])
    def subscribe(self, request, pk=None):
        topic = self.get_object()
        result = subscribe_account(
            request.user, topic, language=resolve_request_language(request)
        )

        if result.outcome == SubscribeOutcome.ALREADY_ACTIVE:
            return Response(
                {
                    "detail": _("Already subscribed to this topic."),
                    "code": "already_subscribed",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if result.outcome == SubscribeOutcome.ALREADY_PENDING:
            return Response(
                {
                    "detail": _("Subscription pending confirmation."),
                    "code": "subscription_pending",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(result.subscription)
        return Response(
            response_serializer.data,
            status=(
                status.HTTP_201_CREATED
                if result.created
                else status.HTTP_200_OK
            ),
        )

    @action(detail=True, methods=["POST"])
    def unsubscribe(self, request, pk=None):
        topic = self.get_object()
        user = request.user

        try:
            subscription = UserSubscription.objects.get(
                user=user,
                topic=topic,
                status=UserSubscription.SubscriptionStatus.ACTIVE,
            )
            subscription.unsubscribe()
            return Response(
                {"detail": _("Successfully unsubscribed.")},
                status=status.HTTP_200_OK,
            )
        except UserSubscription.DoesNotExist:
            return Response(
                {
                    "detail": _("You are not subscribed to this topic."),
                    "code": "not_subscribed",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


user_subscription_config: SerializersConfig = {
    **crud_config(
        list=UserSubscriptionSerializer,
        detail=UserSubscriptionDetailSerializer,
        write=UserSubscriptionWriteSerializer,
    ),
    "bulk_update": ActionConfig(
        request=BulkSubscriptionSerializer,
        operation_id="bulkUpdateUserSubscriptions",
        summary=_("Bulk update user subscriptions"),
        description=_("Subscribe or unsubscribe from multiple topics at once."),
        tags=["User Subscriptions"],
        responses={
            200: BulkSubscriptionResultSerializer,
        },
    ),
    "confirm": ActionConfig(
        response=UserSubscriptionDetailSerializer,
        operation_id="confirmUserSubscription",
        summary=_("Confirm a user subscription"),
        description=_(
            "Confirm a pending subscription using the confirmation token."
        ),
        tags=["User Subscriptions"],
        responses={
            200: UserSubscriptionDetailSerializer,
            400: ErrorResponseSerializer,
            410: ErrorResponseSerializer,
        },
    ),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=UserSubscription,
        display_config={
            "tag": "User Subscription",
        },
        serializers_config=user_subscription_config,
        error_serializer=ErrorResponseSerializer,
    )
)
class UserSubscriptionViewSet(BaseModelViewSet):
    queryset = UserSubscription.objects.none()
    serializers_config = user_subscription_config

    permission_classes = [IsOwnerOrAdmin]

    def get_permissions(self):
        return [IsNewsletterEnabled(), *super().get_permissions()]

    filterset_class = UserSubscriptionFilter
    ordering_fields = [
        "subscribed_at",
        "unsubscribed_at",
        "created_at",
        "updated_at",
        "status",
        "topic__category",
    ]
    ordering = ["-subscribed_at"]
    search_fields = [
        "topic__translations__name",
        "topic__translations__description",
        "topic__slug",
    ]

    def get_queryset(self):
        return UserSubscription.objects.for_list().filter(
            user=self.request.user
        )

    def perform_create(self, serializer):
        # Through the one writer, so a topic that needs a click gets a
        # pending row and its confirmation mail, never an active one.
        result = subscribe_account(
            self.request.user,
            serializer.validated_data["topic"],
            language=resolve_request_language(self.request),
        )
        serializer.instance = result.subscription
        if "metadata" in serializer.validated_data:
            serializer.save()

    @action(detail=False, methods=["POST"])
    def bulk_update(self, request):
        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        topic_ids = request_serializer.validated_data["topic_ids"]
        action = request_serializer.validated_data["action"]
        user = request.user

        existing_topics = list(
            SubscriptionTopic.objects.filter(id__in=topic_ids, is_active=True)
        )

        if len(existing_topics) != len(topic_ids):
            existing_ids = [topic.id for topic in existing_topics]
            invalid_ids = [tid for tid in topic_ids if tid not in existing_ids]
            return Response(
                {
                    "detail": _("Invalid or inactive topic IDs: {}").format(
                        invalid_ids
                    ),
                    "code": "topic_ids_invalid",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        results = {"success": [], "failed": [], "already_processed": []}

        with transaction.atomic():
            for topic in existing_topics:
                try:
                    if action == "subscribe":
                        result = subscribe_account(
                            user,
                            topic,
                            language=resolve_request_language(request),
                        )
                        if result.outcome in (
                            SubscribeOutcome.SUBSCRIBED,
                            SubscribeOutcome.PENDING_CONFIRMATION,
                        ):
                            results["success"].append(topic.name)
                        else:
                            results["already_processed"].append(topic.name)

                    else:
                        try:
                            subscription = UserSubscription.objects.get(
                                user=user,
                                topic=topic,
                                status=UserSubscription.SubscriptionStatus.ACTIVE,
                            )
                            subscription.unsubscribe()
                            results["success"].append(topic.name)
                        except UserSubscription.DoesNotExist:
                            results["already_processed"].append(topic.name)

                except Exception:
                    # Log the real error server-side; exception text must
                    # not reach the response body (CodeQL
                    # py/stack-trace-exposure).
                    logger.exception(
                        "Subscription bulk_update failed | user=%s topic=%s",
                        user.id,
                        topic.id,
                    )
                    results["failed"].append(
                        {
                            "topic": topic.name,
                            "error": _("Unable to update this subscription."),
                        }
                    )

        return Response(results)

    @action(
        detail=True,
        methods=["POST"],
        permission_classes=[IsAuthenticated],
    )
    def confirm(self, request, pk=None):
        """Authenticated confirm — the owner submits the token from their UI.

        The same rule as the emailed link (``ConfirmSubscriptionByTokenView``)
        because it is the same call: ``UserSubscription.confirm``.
        """
        subscription = self.get_object()
        token = request.data.get("token")
        outcome = confirm_subscription(
            subscription,
            token if isinstance(token, str) else "",
            ip=edge_client_ip(request),
        )
        if outcome == ConfirmOutcome.EXPIRED:
            return Response(
                {
                    "detail": CONFIRMATION_EXPIRED_MESSAGE,
                    "code": "confirmation_expired",
                },
                status=status.HTTP_410_GONE,
            )
        if outcome == ConfirmOutcome.INVALID:
            return Response(
                {
                    "detail": _("Invalid confirmation token."),
                    "code": "confirmation_token_invalid",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            subscription, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)


CONFIRMATION_EXPIRED_MESSAGE = _(
    "This confirmation link has expired. Please subscribe again to get a "
    "new one."
)


class NewsletterSubscribeView(APIView):
    """The storefront newsletter form: subscribe an email address to the
    tenant's default newsletter topic, or to the one the form names, with
    double opt-in.

    Anonymous by design, so it must not tell anyone which addresses it
    knows — not in its answer, and not in its TIMING. The request path is
    therefore the same for every address: the merchant gate, request
    validation, resolving the default topic (404 when there is none —
    a fact about the store, not the address), and a snapshot of the
    consent. Then it ALWAYS enqueues exactly one task and answers 202.
    Every address-dependent step — looking the row up, attaching a
    verified account, (re-)arming with the resend cooldown, the insert
    race, the email — happens in ``user.tasks.subscribe_to_newsletter_task``.
    A confirmed address that skipped the save and the broker publish
    answered measurably faster than a new one; now nothing differs.

    A form on a page may name another newsletter topic of the store
    (``SubscriptionTopic.objects.newsletters``). One that is unknown,
    inactive or no newsletter answers like a store with no default topic.

    The consent snapshot is taken HERE, because it describes this
    request: the exact sentence the visitor agreed to (supplied by the
    storefront server, which renders it), the visitor's IP as far as it
    can be proven (``core.client_ip.edge_client_ip``), the user agent,
    the request language and the time.

    One exception to the uniform answer, and it is not a leak: a SIGNED-IN
    account that submits one of its own verified addresses while already
    confirmed is told so (``status`` ``already_subscribed``) and nothing
    is queued, since the data is its own. Every other submission, signed
    in or not, answers ``pending_confirmation``. An anonymous request
    never reaches that check, so its cost is unchanged; an address that
    is already confirmed gets its answer by email (the task sends the
    "already subscribed" notice).
    """

    permission_classes = [AllowAny]
    throttle_classes = [
        AnonIpRateThrottle,
        UserBudgetThrottle,
        NewsletterSubscribeThrottle,
    ]

    def get_permissions(self):
        # The merchant gate first (404 when off), then AllowAny: the
        # default IsAuthenticatedOrReadOnly would refuse the anonymous
        # POST this endpoint exists for.
        return [IsNewsletterEnabled(), *super().get_permissions()]

    def get_throttles(self):
        # The scoped budget bounds SUBMISSIONS. The availability read is
        # made on every render of the band and must not spend it.
        if self.request.method == "GET":
            return [AnonIpRateThrottle(), UserBudgetThrottle()]
        return super().get_throttles()

    @extend_schema(
        operation_id="getNewsletterAvailability",
        summary=_("Whether the newsletter form can be offered"),
        description=_(
            "True when the store has a default newsletter topic, or the "
            "newsletter topic named by ``topic``, i.e. when a newsletter "
            "form submission can be honoured. Also returns the topic's "
            "display name in the request language for the consent sentence, "
            "or null when unavailable."
        ),
        tags=["User Subscriptions"],
        parameters=[
            OpenApiParameter(
                name="topic",
                type=int,
                location=OpenApiParameter.QUERY,
                required=False,
                description=_(
                    "A newsletter topic to ask about, instead of the store's "
                    "default."
                ),
            ),
        ],
        responses={
            200: NewsletterAvailabilitySerializer,
            404: ErrorResponseSerializer,
        },
    )
    def get(self, request):
        # An empty ``topic`` names none: the store's default.
        raw = request.query_params.get("topic") or None
        if raw is None:
            topic = self._topic(None, with_translations=True)
        else:
            topic_id = parse_id(raw)
            topic = (
                self._topic(topic_id, with_translations=True)
                if topic_id is not None
                else None
            )
        if topic is None:
            return Response({"available": False, "name": None})
        return Response(
            {
                "available": True,
                "name": topic.safe_translation_getter("name"),
            }
        )

    @staticmethod
    def _topic(
        topic_id: int | None, *, with_translations: bool = False
    ) -> SubscriptionTopic | None:
        """The topic a form subscribes to: the one it names, or the store's
        default. An answer about the store, never about the address."""
        topics = SubscriptionTopic.objects
        qs = (
            topics.default_newsletter().named()
            if topic_id is None
            else topics.newsletters().filter(pk=topic_id)
        )
        if with_translations:
            qs = qs.with_translations()
        return qs.first()

    @extend_schema(
        operation_id="subscribeToNewsletter",
        summary=_("Subscribe an email address to the newsletter"),
        description=_(
            "Subscribes an email address to the store's default "
            "newsletter topic, or to the newsletter topic named by "
            "``topic``. Always answers 202 with a ``status``. "
            "``pending_confirmation`` is the answer to every visitor: an "
            "email may follow but is never promised: the confirmation link "
            "(at most one in 10 minutes since the last link) or, for a "
            "subscription that is already confirmed, a notice that says "
            "so (at most one in 10 minutes since the last notice). "
            "``already_subscribed`` is given only to a signed-in account "
            "that submitted one of its own verified addresses while its "
            "own subscription is already confirmed; no email is sent."
        ),
        tags=["User Subscriptions"],
        request=NewsletterSubscribeSerializer,
        responses={
            202: NewsletterSubscribeResponseSerializer,
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            429: ErrorResponseSerializer,
        },
    )
    def post(self, request):
        serializer = NewsletterSubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        topic = self._topic(serializer.validated_data.get("topic"))
        if topic is None:
            return Response(
                {
                    "detail": _(
                        "This store has no newsletter to subscribe to."
                    ),
                    "code": "newsletter_unavailable",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        email = serializer.validated_data["email"]
        if request.user.is_authenticated and (
            holds_active_newsletter_subscription(request.user, topic, email)
        ):
            return Response(
                {
                    "detail": _(
                        "You are already subscribed to the newsletter."
                    ),
                    "status": NewsletterSubscribeStatus.ALREADY_SUBSCRIBED,
                },
                status=status.HTTP_202_ACCEPTED,
            )

        dispatch_on_commit(
            tasks.subscribe_to_newsletter_task,
            kwargs={
                "topic_id": topic.pk,
                "email": email,
                "consent_text": serializer.validated_data["consent_text"],
                "consent_ip": edge_client_ip(request),
                "consent_user_agent": request.headers.get("User-Agent", "")[
                    :512
                ],
                "language": resolve_request_language(request),
                "consented_at": timezone.now().isoformat(),
            },
        )
        return Response(
            {
                "detail": _(
                    "Thank you. Check your inbox for a link to confirm "
                    "your subscription."
                ),
                "status": NewsletterSubscribeStatus.PENDING_CONFIRMATION,
            },
            status=status.HTTP_202_ACCEPTED,
        )


class ConfirmSubscriptionByTokenView(APIView):
    """Public endpoint behind the storefront confirmation page.

    The confirmation token itself is 64 chars of random entropy
    (sufficient authorization); no login required. POST only: the
    emailed link opens a storefront page whose button POSTs here, so a
    mail link scanner that prefetches the link confirms nothing. What
    counts as a valid confirmation — PENDING, matching token, link no
    older than ``CONFIRMATION_TTL`` (else 410) — is
    ``UserSubscription.confirm``, the same rule the signed-in confirm
    applies.

    Deliberately not gated on ``NEWSLETTER_ENABLED``: links in emails
    already sent must keep working after the feature is turned off.
    Tokens are rows in the tenant's own schema, so one issued by another
    store is simply unknown here.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    class ConfirmResponseSerializer(serializers.Serializer):
        status = serializers.CharField()
        topic = serializers.CharField(required=False)

    serializer_class = ConfirmResponseSerializer

    @extend_schema(
        operation_id="confirmSubscriptionByToken",
        summary=_("Confirm a pending subscription via email token"),
        tags=["User Subscriptions"],
        request=None,
        responses={
            200: ConfirmResponseSerializer,
            400: ErrorResponseSerializer,
            410: ErrorResponseSerializer,
        },
    )
    def post(self, request, token: str):
        subscription = (
            UserSubscription.objects.select_related("user", "topic")
            .filter(
                confirmation_token=token,
                status=UserSubscription.SubscriptionStatus.PENDING,
            )
            .first()
        )
        outcome = (
            confirm_subscription(
                subscription, token, ip=edge_client_ip(request)
            )
            if subscription is not None
            else ConfirmOutcome.INVALID
        )
        if outcome == ConfirmOutcome.EXPIRED:
            return Response(
                {
                    "detail": CONFIRMATION_EXPIRED_MESSAGE,
                    "code": "confirmation_expired",
                },
                status=status.HTTP_410_GONE,
            )
        if outcome == ConfirmOutcome.INVALID or subscription is None:
            return Response(
                {
                    "detail": _("Invalid confirmation link."),
                    "code": "confirmation_link_invalid",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {"status": "confirmed", "topic": subscription.topic.name},
            status=status.HTTP_200_OK,
        )
