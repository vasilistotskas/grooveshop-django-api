from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from parler.models import TranslatableModel, TranslatedFields

from core.models import SortableModel, TimeStampMixinModel

#: The most questions a post's quiz holds.
MAX_QUIZ_QUESTIONS = 5

#: The options of a question, in the order the reader sees them; the first
#: two are required. Fields, not rows: Django's admin nests no inlines.
QUIZ_OPTION_FIELDS = ("option_1", "option_2", "option_3", "option_4")


def _option(label) -> models.CharField:
    return models.CharField(
        label, max_length=200, blank=True, default="", db_default=""
    )


class BlogQuizQuestion(TranslatableModel, TimeStampMixinModel, SortableModel):
    """One question of the quiz inside a post."""

    id = models.BigAutoField(primary_key=True)
    post = models.ForeignKey(
        "blog.BlogPost",
        related_name="quiz_questions",
        on_delete=models.CASCADE,
        verbose_name=_("Post"),
    )
    correct_option = models.PositiveSmallIntegerField(
        _("Right answer"),
        choices=[
            (number, str(number))
            for number in range(1, len(QUIZ_OPTION_FIELDS) + 1)
        ],
        help_text=_("The number of the right option."),
    )
    translations = TranslatedFields(
        question=models.CharField(
            _("Question"),
            max_length=300,
            blank=True,
            default="",
            db_default="",
        ),
        option_1=_option(_("Option 1")),
        option_2=_option(_("Option 2")),
        option_3=_option(_("Option 3")),
        option_4=_option(_("Option 4")),
        explanation=models.TextField(
            _("Explanation"),
            max_length=1000,
            blank=True,
            default="",
            db_default="",
            help_text=_("Shown with the right answer: why it is right."),
        ),
    )
    #: Translated fields.
    question: str
    option_1: str
    option_2: str
    option_3: str
    option_4: str
    explanation: str

    class Meta(TypedModelMeta):
        verbose_name = _("Quiz question")
        verbose_name_plural = _("Quiz questions")
        ordering = ["sort_order", "id"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            *SortableModel.Meta.indexes,
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(correct_option__gte=1, correct_option__lte=4),
                name="blog_quiz_correct_option_range",
            )
        ]

    def __str__(self):
        return self.safe_translation_getter(
            "question", any_language=True
        ) or gettext("Untitled")

    def get_ordering_queryset(self):
        return BlogQuizQuestion.objects.filter(post_id=self.post_id)


class BlogQuizCompletion(TimeStampMixinModel):
    """A quiz an account was rewarded for. Written only with the points, so
    a reader refused for a reason that may pass can still earn them, and
    nothing is kept about one who earns nothing. Never the answers."""

    id = models.BigAutoField(primary_key=True)
    # The unique constraint's index leads with the account.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="blog_quiz_completions",
        on_delete=models.CASCADE,
        db_index=False,
        verbose_name=_("User"),
    )
    post = models.ForeignKey(
        "blog.BlogPost",
        related_name="quiz_completions",
        on_delete=models.CASCADE,
        verbose_name=_("Post"),
    )
    #: The store's local date, which the daily limit counts by.
    day = models.DateField(_("Day"))
    points = models.PositiveIntegerField(_("Points"))

    class Meta(TypedModelMeta):
        verbose_name = _("Quiz completion")
        verbose_name_plural = _("Quiz completions")
        ordering = ["-created_at"]
        indexes = [*TimeStampMixinModel.Meta.indexes]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "post"], name="blog_quiz_completion_once"
            )
        ]

    def __str__(self):
        return f"{self.user_id}:{self.post_id}"
