from django.utils.translation import gettext_lazy as _

from admin.base import BaseTranslatableStackedInline, TranslatableRowForm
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


class QuizQuestionForm(TranslatableRowForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("question", *QUIZ_OPTION_FIELDS[:2]):
            self.fields[name].required = True

    def clean(self):
        super().clean()
        data = self.cleaned_data
        counts = self._options_of_other_languages()
        if not self.left_untranslated:
            if any(name not in data for name in QUIZ_OPTION_FIELDS[:2]):
                return data
            count = _options_in_order(data.get(n) for n in QUIZ_OPTION_FIELDS)
            if count is None:
                self.add_error(
                    None,
                    _("Fill the options in order, without leaving one empty."),
                )
                return data
            counts.append(count)
        correct = data.get("correct_option")
        if correct and correct > min(counts, default=0):
            self.add_error(
                "correct_option",
                _("The right answer must be an option of every language."),
            )
        return data

    def _options_of_other_languages(self) -> list[int]:
        """How many options each other language the question is written in
        has. Every saved one was filled in order, by this form."""
        if not self.instance.pk:
            return []
        others = self.instance.translations.exclude(
            language_code=self.language_code
        )
        counts = (
            sum(1 for name in QUIZ_OPTION_FIELDS if getattr(other, name))
            for other in others
        )
        return [count for count in counts if count]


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
