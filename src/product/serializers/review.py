from typing import Any

from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from parler_rest.serializers import TranslatableModelSerializer
from rest_framework import serializers

from core.api.schema import generate_schema_multi_lang
from core.utils.serializers import TranslatedFieldExtended
from product import review_answers
from product import tasks as product_tasks
from product.emails import alert_product_name
from product.enum.review import RateEnum, ReviewStatus
from product.models.product import Product
from product.models.review import COMMENT_MAX_LENGTH, ProductReview
from product.models.review_answer import ReviewAnswer
from product.serializers.product import ProductSerializer
from tenant.celery import dispatch_on_commit
from tenant.credentials import tenant_site_name
from tenant.membership import is_store_staff
from user.serializers.account import UserPublicSerializer
from user.services.subscription import lock_account

User = get_user_model()


@extend_schema_field(generate_schema_multi_lang(ProductReview))
class TranslatedFieldsFieldExtend(TranslatedFieldExtended):
    pass


@extend_schema_field(
    generate_schema_multi_lang(
        ProductReview, max_lengths={"comment": COMMENT_MAX_LENGTH}
    )
)
class TranslatedFieldsWriteFieldExtend(TranslatedFieldExtended):
    """The request's ``translations``: the bound is published on what a
    shopper sends, never on what the API answers."""


class ProductBriefSerializer(serializers.ModelSerializer[Product]):
    """Minimal product representation for use in list-level review serializer."""

    name = serializers.SerializerMethodField()
    main_image_path = serializers.ReadOnlyField()

    def get_name(self, obj) -> str | None:
        return obj.safe_translation_getter("name", any_language=True)

    class Meta:
        model = Product
        fields = ("id", "name", "slug", "main_image_path")


class ReviewAnswerSerializer(serializers.ModelSerializer[ReviewAnswer]):
    """The store's answer as everybody reads it: signed with the store's
    name, never with the staff member's."""

    store_name = serializers.SerializerMethodField()
    language = serializers.CharField(source="language_code", read_only=True)

    class Meta:
        model = ReviewAnswer
        fields = ("text", "language", "store_name", "created_at", "edited_at")
        read_only_fields = fields

    def get_store_name(self, answer: ReviewAnswer) -> str:
        return tenant_site_name()


def wrote(user: Any, review: ProductReview) -> bool:
    """Whether *user* is the customer who wrote *review*.

    Staff first: their ids come from the platform's accounts, so one can
    equal a customer's without being that person.
    """
    return not is_store_staff(user) and review.user_id == user.pk


class ProductReviewSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[ProductReview]
):
    translations = TranslatedFieldsFieldExtend(shared_model=ProductReview)
    # PUBLIC serializer: these endpoints serve anonymous readers, and
    # the account serializer carries email/phone/address/birth_date.
    user = UserPublicSerializer(read_only=True)
    product = ProductBriefSerializer(read_only=True)
    is_verified_purchase = serializers.BooleanField(read_only=True)
    # ``required=False`` and not ``read_only``, which the schema would list as
    # required: a storefront generated from it still reads the answers of a
    # Django release rolled back to one without the field.
    answer = ReviewAnswerSerializer(
        source="public_answer",
        required=False,
        allow_null=True,
        help_text=_(
            "The store's answer, null while there is none or the review is "
            "not approved."
        ),
    )

    class Meta:
        model = ProductReview
        fields = (
            "id",
            "product",
            "user",
            "rate",
            "is_verified_purchase",
            "status",
            "is_published",
            "created_at",
            "updated_at",
            "published_at",
            "uuid",
            "translations",
            "answer",
        )
        read_only_fields = (
            "id",
            "created_at",
            "updated_at",
            "published_at",
            "uuid",
        )


class ProductReviewDetailSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[ProductReview]
):
    translations = TranslatedFieldsFieldExtend(shared_model=ProductReview)
    # PUBLIC serializer: these endpoints serve anonymous readers, and
    # the account serializer carries email/phone/address/birth_date.
    user = UserPublicSerializer(read_only=True)
    product = ProductSerializer(read_only=True)
    is_verified_purchase = serializers.BooleanField(read_only=True)
    # ``required=False`` and not ``read_only``, which the schema would list as
    # required: a storefront generated from it still reads the answers of a
    # Django release rolled back to one without the field.
    answer = ReviewAnswerSerializer(
        source="public_answer",
        required=False,
        allow_null=True,
        help_text=_(
            "The store's answer, null while there is none or the review is "
            "not approved."
        ),
    )

    notify_on_answer = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text=_(
            "Whether you asked to be told when the store answers; null on "
            "somebody else's review."
        ),
    )

    class Meta:
        model = ProductReview
        fields = (
            "id",
            "product",
            "user",
            "rate",
            "is_verified_purchase",
            "status",
            "is_published",
            "created_at",
            "updated_at",
            "published_at",
            "uuid",
            "translations",
            "answer",
            "notify_on_answer",
        )
        read_only_fields = (
            "id",
            "created_at",
            "updated_at",
            "published_at",
            "uuid",
        )

    def to_representation(self, instance: ProductReview) -> dict[str, Any]:
        data = super().to_representation(instance)
        # The customer's own choice, so nobody else reads it.
        request = self.context.get("request")
        if request is None or not wrote(request.user, instance):
            data["notify_on_answer"] = None
        return data


class ProductReviewWriteSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[ProductReview]
):
    translations = TranslatedFieldsWriteFieldExtend(shared_model=ProductReview)
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all())

    class Meta:
        model = ProductReview
        fields = (
            "product",
            "rate",
            "status",
            "is_published",
            "translations",
            "notify_on_answer",
        )
        read_only_fields = ("status", "is_published")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A review's product is fixed at creation. Allowing it to change on
        # update would let a user re-point an existing review at a different
        # product they never bought, bypassing the verified-purchase gate
        # (G0303). Make it read-only once the review exists.
        if self.instance is not None:
            self.fields["product"].read_only = True

    def validate_rate(self, value: int) -> int:
        valid_rates = [choice[0] for choice in RateEnum.choices]
        if value not in valid_rates:
            raise serializers.ValidationError(
                _("Invalid rate value."), code="invalid_rate"
            )
        return value

    def create(self, validated_data):
        user = self.context["request"].user
        validated_data["user"] = user
        return super().create(validated_data)

    def validate(self, attrs):
        user = self.context["request"].user
        product = attrs.get("product")

        if (
            self.instance is None
            and ProductReview.objects.filter(
                user=user, product=product
            ).exists()
        ):
            raise serializers.ValidationError(
                _("You have already reviewed this product."),
                code="already_reviewed",
            )

        return attrs

    def save(self, **kwargs):
        """Put a review the owner changed back in front of staff.

        The one place the rule lives, because it is the one write path
        for a shopper (create, PUT and PATCH all end here) and the only
        one that knows who is writing and what the new text is: parler
        pops the translations out of ``validated_data`` inside
        ``super().save()``, after the row is written, so neither
        ``update()`` nor the model's ``save()`` can compare the comment.
        The admin never reaches this serializer, so a staff edit does not
        reset anything.

        An owner's change to the rate or the comment of an approved or
        rejected review sends it back to ``NEW``, which hides it from the
        public list and the averages until it is approved again. An
        update that changes nothing leaves the status alone. Staff are
        emailed once per entry into ``NEW``: on create and on that reset.

        Whether to be told of the store's answer is the customer's own
        choice: from anybody else it is dropped. Turning it on is a new
        consent to that email (``review_answers.renew_consent``), saved with
        the review or not at all: the view holds the transaction.
        """
        if self.instance is not None and not wrote(
            self.context["request"].user, self.instance
        ):
            self.validated_data.pop("notify_on_answer", None)
        created = self.instance is None
        resubmitted = not created and self._owner_changed_the_content()
        if resubmitted:
            kwargs["status"] = ReviewStatus.NEW
        account = (
            lock_account(self.context["request"].user.pk)
            if self._turns_the_notice_on()
            else None
        )
        review = super().save(**kwargs)
        if account is not None:
            review_answers.renew_consent(account, review)
        if created or resubmitted:
            dispatch_on_commit(
                product_tasks.send_review_pending_alert,
                kwargs={
                    "review_id": review.pk,
                    "product_name": alert_product_name(review.product),
                },
            )
        return review

    def _turns_the_notice_on(self) -> bool:
        """Whether the customer asks now to be told of an answer. A client
        sends the choice with every edit, so one that was on already is no
        new choice; a review they were told of has no more to tell."""
        if not self.validated_data.get("notify_on_answer"):
            return False
        review = self.instance
        return review is None or (
            not review.notify_on_answer and review.answer_notified_at is None
        )

    def _owner_changed_the_content(self) -> bool:
        review = self.instance
        assert review is not None  # only an update asks
        if review.status == ReviewStatus.NEW:
            return False
        if not wrote(self.context["request"].user, review):
            return False
        data = self.validated_data
        if "rate" in data and data["rate"] != review.rate:
            return True
        for language, fields in (data.get("translations") or {}).items():
            if "comment" not in fields:
                continue
            current = review.safe_translation_getter(
                "comment", language_code=language, any_language=False
            )
            if (fields["comment"] or "") != (current or ""):
                return True
        return False
