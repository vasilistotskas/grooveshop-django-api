from django.db import models
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from parler_rest.serializers import TranslatableModelSerializer
from rest_framework import serializers

from core.api.record_id_field import RecordIdField
from core.api.schema import generate_schema_multi_lang
from core.utils.serializers import TranslatedFieldExtended
from user.models.subscription import (
    TOPIC_NAME_MAX_LENGTH,
    NewsletterSubscribeStatus,
    SubscriptionTopic,
    UserSubscription,
)
from user.services.subscription import needs_asking


@extend_schema_field(generate_schema_multi_lang(SubscriptionTopic))
class TranslatedFieldsFieldExtend(TranslatedFieldExtended):
    pass


class SubscriptionTopicSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[SubscriptionTopic]
):
    translations = TranslatedFieldsFieldExtend(shared_model=SubscriptionTopic)
    subscriber_count = serializers.SerializerMethodField()

    class Meta:
        model = SubscriptionTopic
        fields = [
            "translations",
            "id",
            "uuid",
            "slug",
            "category",
            "is_active",
            "is_default",
            "requires_confirmation",
            "subscriber_count",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "subscriber_count",
        ]

    def get_subscriber_count(self, obj) -> int:
        if not hasattr(obj, "_subscriber_count"):
            obj._subscriber_count = obj.subscribers.filter(
                status=UserSubscription.SubscriptionStatus.ACTIVE
            ).count()
        return obj._subscriber_count


class SubscriptionTopicDetailSerializer(SubscriptionTopicSerializer):
    class Meta(SubscriptionTopicSerializer.Meta):
        fields = [
            *SubscriptionTopicSerializer.Meta.fields,
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            *SubscriptionTopicSerializer.Meta.read_only_fields,
            "created_at",
            "updated_at",
        ]


class SubscriptionTopicWriteSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[SubscriptionTopic]
):
    translations = TranslatedFieldsFieldExtend(shared_model=SubscriptionTopic)

    class Meta:
        model = SubscriptionTopic
        fields = [
            "translations",
            "slug",
            "category",
            "is_active",
            "is_default",
            "requires_confirmation",
        ]

    def validate_slug(self, value: str) -> str:
        if self.instance and self.instance.slug == value:
            return value

        if SubscriptionTopic.objects.filter(slug=value).exists():
            raise serializers.ValidationError(
                _("A subscription topic with this slug already exists."),
                code="topic_slug_taken",
            )
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)

        def resolved(name):
            if name in attrs:
                return attrs[name]
            if self.instance is not None:
                return getattr(self.instance, name)
            field = SubscriptionTopic._meta.get_field(name)
            assert isinstance(field, models.Field)
            return field.get_default()

        if self.instance is not None and (
            errors := self.instance.unsafe_changes(
                category=resolved("category"),
                requires_confirmation=resolved("requires_confirmation"),
            )
        ):
            raise serializers.ValidationError(errors, code="topic_consent")

        # Mirrors the ``sub_topic_one_default_newsletter`` constraint,
        # which DRF cannot turn into a validator (see the model).
        if (
            resolved("category") == SubscriptionTopic.TopicCategory.NEWSLETTER
            and resolved("is_default")
            and resolved("is_active")
        ):
            others = SubscriptionTopic.objects.default_newsletter()
            if self.instance is not None:
                others = others.exclude(pk=self.instance.pk)
            if others.exists():
                raise serializers.ValidationError(
                    {
                        "is_default": _(
                            "Only one active newsletter topic can be the "
                            "default."
                        )
                    },
                    code="default_topic_exists",
                )
        return attrs


class UserSubscriptionSerializer(serializers.ModelSerializer[UserSubscription]):
    topic_details = SubscriptionTopicSerializer(source="topic", read_only=True)
    topic = serializers.PrimaryKeyRelatedField(
        queryset=SubscriptionTopic.objects.filter(is_active=True),
    )

    class Meta:
        model = UserSubscription
        fields = [
            "id",
            "user",
            "topic",
            "topic_details",
            "status",
            "subscribed_at",
            "unsubscribed_at",
            "metadata",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "topic_details",
            "subscribed_at",
            "unsubscribed_at",
            "created_at",
            "updated_at",
        ]

    def validate_topic(self, value: SubscriptionTopic) -> SubscriptionTopic:
        try:
            topic = SubscriptionTopic.objects.get(id=value.id)
            if not topic.is_active:
                raise serializers.ValidationError(
                    _("This topic is not available for subscription."),
                    code="topic_unavailable",
                )
        except SubscriptionTopic.DoesNotExist as e:
            raise serializers.ValidationError(
                _("Invalid topic ID."), code="topic_invalid"
            ) from e

        if self.instance is None:
            request = self.context.get("request")
            if request and hasattr(request, "user"):
                existing = UserSubscription.objects.filter(
                    user=request.user, topic=value
                ).first()
                if existing:
                    if (
                        existing.status
                        == UserSubscription.SubscriptionStatus.ACTIVE
                    ):
                        raise serializers.ValidationError(
                            _("You are already subscribed to this topic."),
                            code="already_subscribed",
                        )
                    elif (
                        existing.status
                        == UserSubscription.SubscriptionStatus.PENDING
                    ):
                        raise serializers.ValidationError(
                            _(
                                "Your subscription to this topic is pending confirmation."
                            ),
                            code="subscription_pending",
                        )

        return value


class UserSubscriptionDetailSerializer(UserSubscriptionSerializer):
    class Meta(UserSubscriptionSerializer.Meta):
        pass


class UserSubscriptionWriteSerializer(
    serializers.ModelSerializer[UserSubscription]
):
    topic = serializers.PrimaryKeyRelatedField(
        queryset=SubscriptionTopic.objects.filter(is_active=True),
    )

    class Meta:
        model = UserSubscription
        fields = [
            "topic",
            "metadata",
        ]

    def validate_topic(self, value: SubscriptionTopic) -> SubscriptionTopic:
        # A row keeps its topic: moving a confirmed one to another topic
        # would subscribe the person without their click.
        if self.instance is not None and value.pk != self.instance.topic_id:
            raise serializers.ValidationError(
                _(
                    "A subscription keeps its topic. Subscribe to the other one."
                ),
                code="topic_fixed",
            )
        try:
            topic = SubscriptionTopic.objects.get(id=value.id)
            if not topic.is_active:
                raise serializers.ValidationError(
                    _("This topic is not available for subscription."),
                    code="topic_unavailable",
                )
        except SubscriptionTopic.DoesNotExist as e:
            raise serializers.ValidationError(
                _("Invalid topic ID."), code="topic_invalid"
            ) from e

        if self.instance is None:
            request = self.context.get("request")
            if request and hasattr(request, "user"):
                existing = UserSubscription.objects.filter(
                    user=request.user, topic=value
                ).first()
                if existing:
                    if existing.status == (
                        UserSubscription.SubscriptionStatus.ACTIVE
                    ) and not needs_asking(existing, request.user.email):
                        raise serializers.ValidationError(
                            _("You are already subscribed to this topic."),
                            code="already_subscribed",
                        )
                    elif (
                        existing.status
                        == UserSubscription.SubscriptionStatus.PENDING
                    ):
                        raise serializers.ValidationError(
                            _(
                                "Your subscription to this topic is pending confirmation."
                            ),
                            code="subscription_pending",
                        )

        return value


class ConfirmUserSubscriptionSerializer(serializers.Serializer):
    # Without a token the confirm refuses, as for a wrong one. Requiring it
    # here would break a client whose document has no body for this route.
    token = serializers.CharField(
        required=False,
        default="",
        allow_blank=True,
        trim_whitespace=False,
        help_text=_("The token of the confirmation email's link."),
    )


class BulkSubscriptionSerializer(serializers.Serializer):
    topic_ids = serializers.ListField(
        child=serializers.IntegerField(),
        allow_empty=False,
        help_text=_("List of topic IDs to subscribe/unsubscribe"),
    )
    action = serializers.ChoiceField(
        choices=["subscribe", "unsubscribe"],
        help_text=_("Action to perform on the topics"),
    )

    def validate_topic_ids(self, value: list[int]) -> list[int]:
        existing_ids = set(
            SubscriptionTopic.objects.filter(
                id__in=value, is_active=True
            ).values_list("id", flat=True)
        )

        invalid_ids = set(value) - existing_ids
        if invalid_ids:
            raise serializers.ValidationError(
                _("Invalid or inactive topic IDs: {}").format(
                    list(invalid_ids)
                ),
                code="topic_ids_invalid",
            )

        return value


class BulkSubscriptionFailureSerializer(serializers.Serializer):
    topic = serializers.CharField(read_only=True)
    error = serializers.CharField(read_only=True)


class BulkSubscriptionResultSerializer(serializers.Serializer):
    success = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )
    failed = BulkSubscriptionFailureSerializer(many=True, read_only=True)
    already_processed = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )


class MarketingConsentSerializer(serializers.Serializer):
    """An address and the consent to write to it, asked by a form's own
    unticked box."""

    email = serializers.EmailField(max_length=254)
    consent = serializers.BooleanField(
        help_text=_("The visitor ticked the consent box. Must be true."),
    )
    consent_text = serializers.CharField(
        min_length=1,
        max_length=500,
        trim_whitespace=True,
        help_text=_("The exact consent sentence shown to the visitor."),
    )

    def validate_consent(self, value: bool) -> bool:
        if value is not True:
            raise serializers.ValidationError(
                _("Consent is required to subscribe."), code="consent_required"
            )
        return value


class NewsletterSubscribeSerializer(MarketingConsentSerializer):
    """The storefront newsletter form.

    ``consent_text`` is the consent sentence exactly as the visitor saw
    it, in the language it was shown. The storefront server supplies it
    from its own messages; it is stored verbatim as the consent record.
    """

    topic = RecordIdField(
        required=False,
        help_text=_(
            "The newsletter topic to subscribe to. The store's default when "
            "left out."
        ),
    )


class NewsletterAvailabilitySerializer(serializers.Serializer):
    available = serializers.BooleanField(
        read_only=True,
        help_text=_(
            "Whether the store has a default newsletter topic the form "
            "can subscribe to."
        ),
    )
    name = serializers.CharField(
        allow_null=True,
        read_only=True,
        min_length=1,
        max_length=TOPIC_NAME_MAX_LENGTH,
        help_text=_(
            "Display name of the newsletter topic the form subscribes to, "
            "in the request language; null when unavailable."
        ),
    )


class NewsletterSubscribeResponseSerializer(serializers.Serializer):
    detail = serializers.CharField()
    status = serializers.ChoiceField(
        choices=NewsletterSubscribeStatus.choices,
        help_text=_(
            "``pending_confirmation`` for every visitor: an email may "
            "follow, never promised. ``already_subscribed`` only when "
            "the signed-in account submitted one of its own verified "
            "addresses and the account's subscription to the newsletter "
            "is already confirmed; no email is sent then."
        ),
    )
