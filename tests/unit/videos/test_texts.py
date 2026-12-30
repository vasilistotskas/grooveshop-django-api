"""Which videos the texts of a store embed (``videos.texts``), and that a
saved text has its own looked up."""

from __future__ import annotations

from collections.abc import Collection
from typing import ClassVar, Protocol, runtime_checkable
from unittest.mock import patch

import pytest
from parler_rest.fields import TranslatedFieldsField
from rest_framework import serializers

import urls
from blog.models import BlogAuthor, BlogCategory, BlogPost
from builder.factories import (
    BuilderDocumentFactory,
    BuilderReleaseFactory,
    BuilderScheduledPublishFactory,
    BuilderVersionFactory,
)
from builder.models import (
    BuilderDocument,
    BuilderRelease,
    BuilderScheduledPublish,
    ScheduleStatus,
)
from core.cache.invalidation import surfaces_invalidated_by
from page_config.models import ContentPage
from pay_way.models import PayWay
from product.factories.product import ProductFactory
from product.models.category import ProductCategory
from tests.utils.youtube import OTHER_VIDEO, VIDEO, embed, item, listed
from user.factories.account import UserAccountFactory
from videos import texts
from videos.models import EmbeddedVideo
from videos.serializers import EmbeddedVideosMixin

pytestmark = pytest.mark.django_db

#: Every column the storefront draws as HTML, by its translation model.
COLUMNS = {
    "blog.BlogAuthorTranslation": ("bio",),
    "blog.BlogCategoryTranslation": ("intro_text", "footer_text"),
    "blog.BlogPostTranslation": ("body",),
    "page_config.ContentPageTranslation": ("body",),
    "pay_way.PayWayTranslation": (
        "description",
        "instructions",
        "confirmation_note",
    ),
    "product.ProductCategoryTranslation": ("description", "footer_text"),
    "product.ProductTranslation": ("description", "safety_information"),
}


#: One row to translate for each of them.
MASTERS = {
    "blog.BlogAuthorTranslation": lambda: BlogAuthor(user=UserAccountFactory()),
    "blog.BlogCategoryTranslation": lambda: BlogCategory(slug="c"),
    "blog.BlogPostTranslation": lambda: BlogPost(slug="p"),
    "page_config.ContentPageTranslation": lambda: ContentPage(slug="info"),
    "pay_way.PayWayTranslation": lambda: PayWay(key="own"),
    "product.ProductCategoryTranslation": lambda: ProductCategory(slug="c"),
    "product.ProductTranslation": ProductFactory,
}


@pytest.fixture(autouse=True)
def youtube(settings):
    settings.YOUTUBE_DATA_API_KEY = "key"

    def every_video(url, *, params, **kwargs):
        return listed(*(item(i) for i in params["id"].split(",")))

    with patch("videos.youtube.requests.get", side_effect=every_video) as get:
        yield get


def _content(*video_ids: str) -> dict:
    return {
        "sections": {
            "a": {
                "type": "rich_text@1",
                "settings": {"items": [{"html": embed(i)} for i in video_ids]},
            }
        },
        "order": ["a"],
    }


def test_the_columns_are_the_ones_the_storefront_draws():
    assert {
        model._meta.label: columns
        for model, columns in texts.rich_text_columns().items()
    } == COLUMNS
    assert set(MASTERS) == set(COLUMNS)


@pytest.mark.parametrize(
    ("label", "column"),
    [(label, column) for label in COLUMNS for column in COLUMNS[label]],
)
def test_a_video_in_any_of_them_is_found_and_looked_up_when_saved(
    label, column
):
    row = MASTERS[label]()
    row.set_current_language("en")
    setattr(row, column, f"<p>a</p>{embed(VIDEO)}")
    row.save()

    assert {
        video_id: {model._meta.label for model in models}
        for video_id, models in texts.embedded_videos().items()
    } == {VIDEO: {label}}
    assert EmbeddedVideo.objects.get().made_for_kids is False


def test_the_page_builders_drafts_release_and_schedules():
    draft, translated, released, scheduled, cancelled, replaced = (
        f"{n:011d}" for n in range(6)
    )
    BuilderReleaseFactory(
        number=1,
        versions={"page:x": BuilderVersionFactory(data=_content(replaced)).pk},
    )
    document = BuilderDocumentFactory(
        draft=_content(draft),
        draft_i18n={"en": {"a": {"/items/0/html": embed(translated)}}},
    )
    versions = {
        name: BuilderVersionFactory(
            document=document, number=number, data=_content(name)
        ).pk
        for number, name in enumerate((released, scheduled, cancelled), 1)
    }
    BuilderReleaseFactory(number=2, versions={"page:x": versions[released]})
    BuilderScheduledPublishFactory(versions={"page:x": versions[scheduled]})
    BuilderScheduledPublishFactory(
        versions={"page:x": versions[cancelled]},
        status=ScheduleStatus.CANCELLED,
    )

    assert texts.embedded_videos() == {
        draft: {BuilderDocument},
        translated: {BuilderDocument},
        released: {BuilderRelease},
        scheduled: {BuilderScheduledPublish},
    }


def test_a_saved_draft_and_a_new_release_are_looked_up():
    BuilderDocumentFactory(draft=_content(VIDEO))
    assert set(EmbeddedVideo.objects.values_list("pk", flat=True)) == {VIDEO}

    # A rollback saves no draft and no version, only the release.
    version = BuilderVersionFactory(data=_content(OTHER_VIDEO))
    BuilderReleaseFactory(versions={"page:x": version.pk})

    assert set(EmbeddedVideo.objects.values_list("pk", flat=True)) == {
        VIDEO,
        OTHER_VIDEO,
    }


def test_what_a_video_stands_in_has_cached_pages_to_purge():
    """A status that changes purges what a save of the text would
    (``videos.youtube._purge_answers_with``)."""
    for model in (*texts.rich_text_columns(), BuilderRelease):
        assert surfaces_invalidated_by(model), model._meta.label


def _subclasses[T](cls: type[T]) -> set[type[T]]:
    return {
        found
        for child in cls.__subclasses__()
        for found in (child, *_subclasses(child))
    }


class _Meta(Protocol):
    fields: ClassVar[Collection[str]]


@runtime_checkable
class _NamesItsFields(Protocol):
    """A model serializer: its own ``Meta`` lists what it serves."""

    Meta: type[_Meta]


def _fields_named_by(serializer: type) -> Collection[str]:
    assert isinstance(serializer, _NamesItsFields), serializer
    return serializer.Meta.fields


def _translated_model(serializer: type[serializers.Serializer]):
    """The model whose texts it serves in every language, or ``None``."""
    field = serializer._declared_fields.get("translations")
    return (
        field.shared_model if isinstance(field, TranslatedFieldsField) else None
    )


def _rich_texts_served(serializer: type[serializers.Serializer]) -> set[str]:
    field = serializer._declared_fields.get("translations")
    shared = _translated_model(serializer)
    if shared is None:
        return set()
    translation = shared._parler_meta.root_model
    columns = texts.rich_text_columns().get(translation, ())
    row = getattr(field, "serializer_class", None)
    served = row.Meta.fields if row else columns
    return set(columns) & set(served)


#: Served only inside an answer whose own list covers its text: a product's
#: ``embeddedVideos`` reads every rich text of the row, the safety
#: information too.
LISTED_BY_THE_ANSWER_AROUND_IT = {"ProductSafetySerializer"}


def test_every_answer_that_carries_a_rich_text_lists_its_videos():
    # The root URL conf imports every view, and with it every serializer.
    assert urls.urlpatterns
    # Plain serializers too: an AI app's answers are ones.
    carrying = {
        serializer
        for serializer in _subclasses(serializers.Serializer)
        if not serializer.__name__.endswith("WriteSerializer")
        and _rich_texts_served(serializer)
    }

    assert {
        serializer.__name__
        for serializer in carrying
        if not issubclass(serializer, EmbeddedVideosMixin)
        or (
            issubclass(serializer, serializers.ModelSerializer)
            and "embedded_videos" not in _fields_named_by(serializer)
        )
    } == LISTED_BY_THE_ANSWER_AROUND_IT
    assert {
        _translated_model(serializer)._meta.label for serializer in carrying
    } == {
        "blog.BlogAuthor",
        "blog.BlogCategory",
        "blog.BlogPost",
        "page_config.ContentPage",
        "pay_way.PayWay",
        "product.Product",
        "product.ProductCategory",
    }
