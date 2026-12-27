"""Every translated model names a row in whichever language it was written.

Staff read these names in lists, on pages and in the admin's history, which
names a row after it is deleted. Each model is given one text, in the language
in use and then in the other one, and must say the same of both.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.conf import settings
from django.db import models
from django.utils.translation import override
from parler.models import TranslatableModel as ParlerTranslatableModel

from blog.factories.post import BlogPostFactory
from blog.models.quiz import BlogQuizQuestion
from core.models import TranslatableModel
from core.utils.translations import translation_rows
from tests.unit.admin.test_changelist_query_growth import _builder

pytestmark = pytest.mark.django_db

TRANSLATED = [
    model
    for model in apps.get_models()
    if issubclass(model, ParlerTranslatableModel)
    and not model.__module__.startswith("tests.")
]
LANGUAGES = [code for code, _name in settings.LANGUAGES]


def _question() -> None:
    BlogQuizQuestion.objects.create(post=BlogPostFactory(), correct_option=1)


def _row_without_a_text(model: type[TranslatableModel]) -> Any:
    """A row of *model* that has no translation at all."""
    build = _question if model is BlogQuizQuestion else _builder(model)
    assert build is not None, f"no way to build a {model._meta.label}"
    build()
    row = model._base_manager.latest("pk")
    texts = translation_rows(row).model
    texts._base_manager.filter(master_id=row.pk).delete()
    return row


def _write(row: Any, language: str) -> None:
    text = translation_rows(row).model(master=row, language_code=language)
    for field in text._meta.concrete_fields:
        if (
            isinstance(field, models.CharField | models.TextField)
            and field.name != "language_code"
            and not field.choices
        ):
            setattr(text, field.name, "Words")
    text.save()


def _read(row: Any) -> Any:
    return type(row)._base_manager.get(pk=row.pk)


def test_every_translated_model_has_the_projects_base():
    assert TRANSLATED
    assert [
        model._meta.label
        for model in TRANSLATED
        if not issubclass(model, TranslatableModel)
    ] == []


@pytest.mark.parametrize(
    "model", [pytest.param(m, id=m._meta.label) for m in TRANSLATED]
)
@pytest.mark.parametrize("used", LANGUAGES)
def test_a_row_written_in_one_language_has_its_name_in_the_other(model, used):
    [other] = [code for code in LANGUAGES if code != used]
    row = _row_without_a_text(model)
    with override(used):
        nameless = str(_read(row))
        _write(row, used)
        name = str(_read(row))
        translation_rows(row).update(language_code=other)
        opened = _read(row)
        # A page asks for the text in its own language first.
        assert not opened.has_translation(used)
        listed = str(_read(row))
        opened.delete()
        deleted = str(opened)

    assert "None" not in nameless
    assert listed == name
    assert deleted == name
