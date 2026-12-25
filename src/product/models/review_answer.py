from __future__ import annotations

from django.core.validators import MaxLengthValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from simple_history.models import HistoricalRecords

from core.models import TimeStampMixinModel
from product.models.review import ProductReview
from tenant.staff_actors import (
    StaffActor,
    history_user_getter,
    history_user_setter,
)
lazy from user.models.account import UserAccount

#: The longest answer, in characters: as long as the review it answers may be.
ANSWER_MAX_LENGTH = 1000


class ReviewAnswer(TimeStampMixinModel):
    """The store's one public answer to a customer's review.

    Shown under the review, signed with the store's name and never with the
    staff member's, and only while the review itself is approved
    (``public_answer``). Written, edited and removed only through
    ``product.review_answers``, which checks the text; every change leaves
    a history row, a removal too. The history goes with the review
    (``product.signals.forget_answers_of_deleted_review``): an answer can
    name the customer it answers.
    """

    id = models.BigAutoField(primary_key=True)
    review = models.OneToOneField(
        ProductReview,
        related_name="answer",
        on_delete=models.CASCADE,
        verbose_name=_("Review"),
    )
    text = models.TextField(
        _("Answer"),
        max_length=ANSWER_MAX_LENGTH,
        validators=[MaxLengthValidator(ANSWER_MAX_LENGTH)],
    )
    language_code = models.CharField(_("Language"), max_length=15)
    edited_at = models.DateTimeField(
        _("Edited at"),
        null=True,
        blank=True,
        help_text=_("When its text last changed; empty until it does."),
    )
    written_by_staff_id = models.BigIntegerField(
        _("Written by (staff)"),
        null=True,
        blank=True,
        help_text=_(
            "Id of the platform staff member who last wrote this answer "
            "(public schema, not a store user). Read it through "
            "``written_by_staff``."
        ),
    )
    written_by_staff = StaffActor()

    #: Who, for the next history row (simple-history).
    _history_user: UserAccount

    history = HistoricalRecords(
        history_user_id_field=models.BigIntegerField(null=True),
        history_user_getter=history_user_getter,
        history_user_setter=history_user_setter,
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Review answer")
        verbose_name_plural = _("Review answers")
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=~Q(text=""), name="review_answer_text_not_empty"
            ),
        ]
        indexes = [*TimeStampMixinModel.Meta.indexes]

    def __str__(self) -> str:
        return f"{self.review_id}: {self.text[:50]}"
