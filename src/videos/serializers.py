from __future__ import annotations

from collections.abc import Iterable
from typing import Any, cast

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from videos import texts, youtube

_STATUSES = "videos_made_for_kids"


class EmbeddedVideoSerializer(serializers.Serializer):
    video_id = serializers.CharField(read_only=True)
    made_for_kids = serializers.BooleanField(
        read_only=True,
        allow_null=True,
        help_text=_(
            "Whether YouTube says the video is Made For Kids. Null when that "
            "is not known, which is never a no: treat it as one that is."
        ),
    )


def embedded_videos(
    video_ids: Iterable[str], statuses: dict[str, bool]
) -> list[dict[str, Any]]:
    return [
        {"video_id": video_id, "made_for_kids": statuses.get(video_id)}
        for video_id in video_ids
    ]


def with_embedded_videos(payload: dict[str, Any]) -> dict[str, Any]:
    """A page builder answer with the videos its documents embed. Added to
    the finished answer and never cached with it: what is known of a video
    changes while a release does not."""
    video_ids = texts.videos_of_document(payload)
    return {
        **payload,
        "embedded_videos": embedded_videos(
            video_ids, youtube.made_for_kids() if video_ids else {}
        ),
    }


@extend_schema_field(EmbeddedVideoSerializer(many=True))
class EmbeddedVideosField(serializers.Field):
    """The YouTube videos the rich texts of a translated row embed, in every
    language, each once. One query for a whole answer, and only when a text
    in it embeds a video: the statuses are kept in the serializer context.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs["source"] = "*"
        kwargs["read_only"] = True
        super().__init__(**kwargs)

    def to_representation(self, value: Any) -> list[dict[str, Any]]:
        video_ids = dict.fromkeys(
            video_id
            for translation in value.translations.all()
            for video_id in texts.videos_of_row(translation)
        )
        return embedded_videos(video_ids, self._statuses() if video_ids else {})

    def _statuses(self) -> dict[str, bool]:
        # The one dict every nested serializer of the answer is handed.
        context = cast("dict[str, Any]", self.context)
        if _STATUSES not in context:
            context[_STATUSES] = youtube.made_for_kids()
        return context[_STATUSES]


# The ``embedded_videos`` of a serializer that serves rich text. A comment,
# not a docstring: drf-spectacular would publish a docstring as the
# description of every serializer that mixes this in.
class EmbeddedVideosMixin(serializers.Serializer):
    embedded_videos = EmbeddedVideosField(
        help_text=_(
            "The YouTube videos the texts embed, in every language, each once."
        )
    )
