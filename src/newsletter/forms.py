"""The campaign's admin form: its texts, and whom of the topic it is for."""

from __future__ import annotations

from typing import Any

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from parler.forms import TranslatableModelForm
from unfold.widgets import (
    INPUT_CLASSES,
    UnfoldAdminSelect2Widget,
    UnfoldAdminSelectWidget,
)

from newsletter.models import NewsletterCampaign
from newsletter.part import Part
from product.models import ProductCategory

#: The form's fields for a campaign's ``part``, by the condition's name.
PART_FIELDS = {
    "language": "part_language",
    "bought": "part_bought",
    "last_from": "part_last_from",
    "last_before": "part_last_before",
    "category": "part_category",
}


def _categories(chosen: int | None) -> list[tuple[int | str, str]]:
    """Every category under its parents' names. The one *chosen* stays in the
    list when it was deleted, so that saving the page does not drop the
    condition and widen the campaign unseen."""
    names: dict[int, str] = {}
    for category in ProductCategory.objects.prefetch_related(
        "translations"
    ).order_by("tree_id", "lft"):
        name = (
            category.safe_translation_getter("name", any_language=True)
            or category.slug
        )
        above = names.get(category.parent_id)
        names[category.pk] = f"{above} › {name}" if above else name
    choices: list[tuple[int | str, str]] = [
        ("", gettext("Everybody")),
        *names.items(),
    ]
    if chosen is not None and chosen not in names:
        choices.append((chosen, gettext("A category that was deleted")))
    return choices


def _day(label: Any, help_text: Any) -> forms.DateField:
    return forms.DateField(
        label=label,
        help_text=help_text,
        required=False,
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={"type": "date", "class": " ".join(INPUT_CLASSES)},
        ),
    )


class CampaignForm(TranslatableModelForm):
    part_language = forms.ChoiceField(
        label=_("Language they read"),
        required=False,
        choices=[("", _("Everybody")), *settings.LANGUAGES],
        widget=UnfoldAdminSelectWidget,
    )
    part_bought = forms.TypedChoiceField(
        label=_("Purchases"),
        required=False,
        coerce=lambda value: value == "yes",
        empty_value=None,
        choices=[
            ("", _("Everybody")),
            ("yes", _("Has bought from the store")),
            ("no", _("Has never bought from the store")),
        ],
        widget=UnfoldAdminSelectWidget,
        help_text=_(
            "A purchase is an order that was paid or delivered, and neither "
            "canceled nor returned. Whoever refused emails about similar "
            "products, at the checkout for example, is not chosen by their "
            "purchases: they are left out, also of those who never bought."
        ),
    )
    part_last_from = _day(
        _("Last purchase on or after"),
        _("Whoever bought on this day or since."),
    )
    part_last_before = _day(
        _("Last purchase before"),
        _("Whoever has bought, but not since this day."),
    )
    part_category = forms.TypedChoiceField(
        label=_("Bought from the category"),
        required=False,
        coerce=int,
        empty_value=None,
        widget=UnfoldAdminSelect2Widget,
        help_text=_(
            "Its subcategories count too. Do not choose a category that "
            "reveals somebody's health, sex life or sexual orientation, "
            "religion or beliefs, political opinions, racial or ethnic "
            "origin, trade union membership, or genetic or biometric data: "
            "that needs their explicit consent."
        ),
    )

    class Meta:
        model = NewsletterCampaign
        exclude = ("part",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        saved = Part.read(self.instance.part)
        category = self.fields["part_category"]
        assert isinstance(category, forms.TypedChoiceField)
        category.choices = _categories(saved.category)
        for condition, name in PART_FIELDS.items():
            self.initial.setdefault(name, getattr(saved, condition))
        if saved.bought is not None:
            self.initial["part_bought"] = "yes" if saved.bought else "no"

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or self.cleaned_data
        picked = {
            condition: cleaned.get(name)
            for condition, name in PART_FIELDS.items()
        }
        picked["language"] = picked["language"] or None
        purchases = ("last_from", "last_before", "category")
        if picked["bought"] is False and any(
            picked[each] is not None for each in purchases
        ):
            self.add_error(
                "part_bought",
                gettext(
                    "Whoever never bought has no last purchase and no "
                    "category. Take those off, or change this."
                ),
            )
            return cleaned
        part = Part(**picked)
        try:
            self.instance.part = Part.read(part.as_json()).as_json()
        except ValidationError as error:
            self.add_error("part_last_before", error)
        return cleaned
