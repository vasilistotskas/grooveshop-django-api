from django.utils.translation import gettext_lazy as _
from parler.forms import TranslatableModelForm

from admin.base import BaseTranslatableStackedInline
from blog.models.quiz import (
    MAX_QUIZ_QUESTIONS,
    QUIZ_OPTION_FIELDS,
    BlogQuizQuestion,
)


def _options_in_order(values) -> int | None:
    """How many options *values* holds, or ``None`` with a gap among them."""
    filled = [bool((value or "").strip()) for value in values]
    count = filled.index(False) if False in filled else len(filled)
    return None if any(filled[count:]) else count


class QuizQuestionForm(TranslatableModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("question", *QUIZ_OPTION_FIELDS[:2]):
            self.fields[name].required = True
        # A new question has no place yet: the model gives it the last one.
        self.fields["sort_order"].required = False

    def clean(self):
        super().clean()
        data = self.cleaned_data
        if any(name not in data for name in QUIZ_OPTION_FIELDS[:2]):
            return data
        count = _options_in_order(data.get(n) for n in QUIZ_OPTION_FIELDS)
        if count is None:
            self.add_error(
                None,
                _("Fill the options in order, without leaving one empty."),
            )
            return data
        correct = data.get("correct_option")
        if correct and correct > self._fewest_options(count):
            self.add_error(
                "correct_option",
                _("The right answer must be an option of every language."),
            )
        return data

    def _fewest_options(self, count: int) -> int:
        """The fewest options any language of the question has, *count*
        being the one in the form."""
        if not self.instance.pk:
            return count
        others = self.instance.translations.exclude(
            language_code=self.instance.get_current_language()
        )
        # Every saved language was filled in order, by this form.
        counts = [
            sum(1 for name in QUIZ_OPTION_FIELDS if getattr(other, name))
            for other in others
        ]
        return min([count, *counts])


class BlogQuizQuestionInline(BaseTranslatableStackedInline):
    model = BlogQuizQuestion
    form = QuizQuestionForm
    fields = (
        "question",
        *QUIZ_OPTION_FIELDS,
        "correct_option",
        "explanation",
        "sort_order",
    )
    extra = 0
    max_num = MAX_QUIZ_QUESTIONS
    tab = True
    # Dragging a row sets its ``sort_order``.
    ordering_field = "sort_order"
    hide_ordering_field = True
    verbose_name_plural = _("Quiz")

    def get_formset(self, request, obj=None, **kwargs):
        # ``max_num`` alone only hides the "add" link.
        return super().get_formset(request, obj, validate_max=True, **kwargs)
