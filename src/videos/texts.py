"""Which YouTube videos the texts of a store embed: the one place that knows
every text a video can stand in.

A text is a ``RichTextField`` column, whichever app owns it, or a rich text
setting of a page builder document. The columns are found by their field
class, so a new one is covered from the day it exists
(``tests/unit/videos/test_texts.py`` lists them).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping
from functools import cache
from typing import Any

from django.apps import apps
from django.db.models import Model

from builder.models import (
    BuilderDocument,
    BuilderRelease,
    BuilderScheduledPublish,
    BuilderVersion,
    ScheduleStatus,
)
from core.fields.rich_text import RichTextField
from core.utils.embeds import youtube_video_ids

#: Rich text no page shows and whose validator refuses every player, so no
#: video can stand in it: a campaign is read in a mail program
#: (``newsletter.validators``).
_NO_PLAYERS = frozenset({("newsletter.NewsletterCampaignTranslation", "body")})


@cache
def rich_text_columns() -> dict[type[Model], tuple[str, ...]]:
    """Each model with rich text columns a video can stand in, and their
    names."""
    found = {}
    for model in apps.get_models():
        columns = tuple(
            field.attname
            for field in model._meta.concrete_fields
            if isinstance(field, RichTextField)
            and (model._meta.label, field.attname) not in _NO_PLAYERS
        )
        if columns:
            found[model] = columns
    return found


def videos_of_row(row: Model) -> list[str]:
    """The videos the rich texts of ``row`` embed, each once."""
    return _each_once(
        getattr(row, column) for column in rich_text_columns()[type(row)]
    )


def videos_of_document(content: Any) -> list[str]:
    """The videos any text inside a page builder's JSON embeds, each once."""
    return _each_once(_strings(content))


def videos_of_release(release: BuilderRelease) -> list[str]:
    """The videos of every document ``release`` publishes, each once."""
    return videos_of_document(_versions(release.versions.values()))


def embedded_videos() -> dict[str, set[type[Model]]]:
    """Every video a text of this store embeds, with the models whose rows
    embed it. In any language, drafts and scheduled content included, so what
    is known about a video is there when its text goes live."""
    found: dict[str, set[type[Model]]] = defaultdict(set)
    for model, columns in rich_text_columns().items():
        for column in columns:
            texts = model._base_manager.filter(
                **{f"{column}__contains": "<iframe"}
            ).values_list(column, flat=True)
            for text in texts.iterator():
                for video_id in youtube_video_ids(text):
                    found[video_id].add(model)
    for owner, contents in _builder_contents():
        for video_id in videos_of_document(contents):
            found[video_id].add(owner)
    return dict(found)


def _builder_contents() -> Iterator[tuple[type[Model], Any]]:
    """What the page builder shows or will show: the drafts, the current
    release, and each publish that waits for its time."""
    yield (
        BuilderDocument,
        list(BuilderDocument.objects.values_list("draft", "draft_i18n")),
    )
    current = BuilderRelease.objects.order_by("-number").first()
    if current is not None:
        yield BuilderRelease, _versions(current.versions.values())
    waiting = BuilderScheduledPublish.objects.filter(
        status=ScheduleStatus.PENDING
    ).values_list("versions", flat=True)
    yield (
        BuilderScheduledPublish,
        _versions(pk for versions in waiting for pk in versions.values()),
    )


def _versions(pks) -> list[tuple[Any, Any]]:
    return list(
        BuilderVersion.objects.filter(pk__in=set(pks)).values_list(
            "data", "i18n"
        )
    )


def _strings(content: Any) -> Iterator[str]:
    if isinstance(content, str):
        yield content
    elif isinstance(content, Mapping):
        for value in content.values():
            yield from _strings(value)
    elif isinstance(content, list | tuple):
        for value in content:
            yield from _strings(value)


def _each_once(texts) -> list[str]:
    return list(
        dict.fromkeys(
            video_id for text in texts for video_id in youtube_video_ids(text)
        )
    )
