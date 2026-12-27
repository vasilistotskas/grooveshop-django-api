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
from parler.models import TranslatedFieldsModel

from blog.factories.category import BlogCategoryFactory
from core.models import TranslatableModel
from core.utils.translations import translation_rows
from tests.utils.admin_rows import builder_for

pytestmark = pytest.mark.django_db

TRANSLATED = [
    model
    for model in apps.get_models()
    if issubclass(model, ParlerTranslatableModel)
    and not model.__module__.startswith("tests.")
]
#: The models with a row of such a model beside them, and the names of those
#: relations.
BELONGS = [
    (model, parents)
    for model in apps.get_models()
    if builder_for(model) is not None
    and not model.__module__.startswith("tests.")
    and not issubclass(model, TranslatedFieldsModel)
    and (
        parents := [
            field.name
            for field in model._meta.concrete_fields
            if field.related_model in TRANSLATED
        ]
    )
]
LANGUAGES = [code for code, _name in settings.LANGUAGES]


def _row_without_a_text(model: type[TranslatableModel]) -> Any:
    """A row of *model* that has no translation at all."""
    build = builder_for(model)
    assert build is not None, f"no way to build a {model._meta.label}"
    build()
    row = model._base_manager.latest("pk")
    _erase_the_texts_of(row)
    return row


def _erase_the_texts_of(row: Any) -> None:
    texts = translation_rows(row).model
    texts._base_manager.filter(master_id=row.pk).delete()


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


@pytest.mark.parametrize(
    "model", [pytest.param(m, id=m._meta.label) for m in TRANSLATED]
)
def test_a_row_without_a_text_is_named_after_its_deletion(model):
    row = _read(_row_without_a_text(model))

    row.delete()

    assert "None" not in str(row)


@pytest.mark.parametrize(
    ("model", "parents"),
    [pytest.param(m, p, id=m._meta.label) for m, p in BELONGS],
)
def test_a_row_is_named_beside_a_parent_without_a_text(model, parents):
    """A name that quotes another row's does not quote "None" for it."""
    build = builder_for(model)
    assert build is not None
    build()
    row = model._base_manager.latest("pk")
    named_before = str(row)
    for parent in parents:
        if (named := getattr(row, parent)) is not None:
            _erase_the_texts_of(named)

    assert str(_read(row)).count("None") == named_before.count("None")


def test_a_deleted_category_of_the_blog_keeps_its_path():
    """Its place in the tree is closed with it: the path is of the parents."""
    top = BlogCategoryFactory(parent=None)
    middle = BlogCategoryFactory(parent=top)
    row = BlogCategoryFactory(parent=middle)
    path = str(_read(row))
    assert path.count(" / ") == 2

    opened = _read(row)
    opened.delete()

    assert str(opened) == path
