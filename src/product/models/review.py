from __future__ import annotations

from django.contrib.postgres.indexes import BTreeIndex
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import MaxLengthValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from parler.models import TranslatableModel, TranslatedFields

from core.models import PublishableModel, TimeStampMixinModel, UUIDModel
from product.enum.review import RateEnum, ReviewStatus
from product.managers.review import ProductReviewManager, purchase_items
lazy from product.models.review_answer import ReviewAnswer

#: The longest comment a review may carry, in characters. It is what the
#: storefront's review form already allows; every reader (the list, the
#: admin, the agent gateway's chat tool) holds the text whole.
COMMENT_MAX_LENGTH = 1000


class ProductReview(
    TranslatableModel, TimeStampMixinModel, PublishableModel, UUIDModel
):
    id = models.BigAutoField(primary_key=True)
    product = models.ForeignKey(
        "product.Product",
        related_name="reviews",
        on_delete=models.CASCADE,
        verbose_name=_("Product"),
    )
    user = models.ForeignKey(
        "user.UserAccount",
        related_name="product_reviews",
        on_delete=models.CASCADE,
        verbose_name=_("User"),
    )
    rate = models.PositiveSmallIntegerField(_("Rate"), choices=RateEnum.choices)
    status = models.CharField(
        _("Status"),
        max_length=250,
        choices=ReviewStatus.choices,
        default=ReviewStatus.NEW,
    )
    notify_on_answer = models.BooleanField(
        _("Tell the customer of an answer"),
        default=False,
        db_default=False,
        help_text=_(
            "The customer asked to be told, by email and in their account, "
            "when the store answers this review. Only they can turn it on."
        ),
    )
    answer_notified_at = models.DateTimeField(
        _("Told of an answer at"),
        null=True,
        blank=True,
        help_text=_(
            "When the customer was told that the store answered. Once per "
            "review: an edit, or an answer written again, tells nobody."
        ),
    )
    translations = TranslatedFields(
        comment=models.TextField(
            _("Comment"),
            max_length=COMMENT_MAX_LENGTH,
            validators=[MaxLengthValidator(COMMENT_MAX_LENGTH)],
            blank=True,
            null=True,
        )
    )

    objects: ProductReviewManager = ProductReviewManager()

    #: Translated (parler): read and written in the current language.
    comment: str | None
    #: The reverse of ``ReviewAnswer.review``; raises when there is none,
    #: so read ``store_answer`` or ``public_answer``.
    answer: ReviewAnswer

    class Meta(TypedModelMeta):
        verbose_name = _("Product Review")
        verbose_name_plural = _("Product Reviews")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["product", "user"], name="unique_product_review"
            )
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            *PublishableModel.Meta.indexes,
            BTreeIndex(fields=["status"], name="product_review_status_ix"),
            BTreeIndex(fields=["rate"], name="product_review_rate_ix"),
            BTreeIndex(fields=["product"], name="product_review_product_ix"),
            BTreeIndex(fields=["user"], name="product_review_user_ix"),
            BTreeIndex(
                fields=["product", "status"],
                name="prod_rev_product_status_ix",
            ),
            BTreeIndex(
                fields=["product", "rate"],
                name="prod_rev_product_rate_ix",
            ),
        ]

    def __str__(self):
        comment_snippet = (
            (
                self.safe_translation_getter("comment", any_language=True)[:50]
                + "..."
            )
            if self.comment
            else gettext("No comment")
        )
        return gettext("Review by %(user)s on %(product)s: %(comment)s") % {
            "user": self.user.email,
            "product": self.product,
            "comment": comment_snippet,
        }

    @property
    def is_verified_purchase(self) -> bool:
        """Whether the author has a delivered and paid order for the product
        (``purchase_items``).

        Reads the ``verified_purchase`` annotation of ``for_list()`` when
        present; a bare instance falls back to one query.
        """
        if "verified_purchase" in self.__dict__:
            return self.__dict__["verified_purchase"]
        return purchase_items(
            user=self.user_id, product=self.product_id
        ).exists()

    @property
    def store_answer(self) -> ReviewAnswer | None:
        """The store's answer, whoever may read it (staff, its writer)."""
        try:
            return self.answer
        except ObjectDoesNotExist:
            return None

    @property
    def public_answer(self) -> ReviewAnswer | None:
        """The store's answer as shoppers see it: only with an approved
        review. A review its customer changed waits for approval again, and
        an answer to the earlier words waits with it."""
        if self.status != ReviewStatus.TRUE:
            return None
        return self.store_answer

    @property
    def stars(self) -> str:
        """The rate on the five-star scale shoppers see ("4.5/5").

        ``rate`` runs 1 to 10 (half stars), so the stars are half of it.
        """
        return f"{self.rate / 2:g}/5"

    @property
    def reviewer_label(self) -> str:
        """The author as staff read them (``UserAccount.staff_label``)."""
        return self.user.staff_label

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        self.sync_publication()
        if update_fields is not None and "status" in update_fields:
            kwargs["update_fields"] = {
                *update_fields,
                "is_published",
                "published_at",
            }
        super().save(*args, **kwargs)

    def sync_publication(self) -> None:
        """Make ``is_published`` / ``published_at`` follow ``status``.

        Only an approved review is public, so the publish date is the
        moment it became approved: set on entering ``TRUE`` (kept while
        it stays there, so a staff edit of the text does not move it),
        cleared on every other status. Every instance save runs this, so
        the admin change form and the API cannot forget it; a queryset
        ``update()`` bypasses ``save`` and uses
        ``ProductReviewQuerySet.moderate`` instead.
        """
        if self.status == ReviewStatus.TRUE:
            self.is_published = True
            if self.published_at is None:
                self.published_at = timezone.now()
        else:
            self.is_published = False
            self.published_at = None

    def clean(self):
        valid_rates = [choice[0] for choice in RateEnum.choices]
        if self.rate not in valid_rates:
            raise ValidationError(_("Invalid rate value."))
        super().clean()
