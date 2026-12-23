"""A saved text that embeds YouTube videos has them looked up at once, so a
new video does not wait for the daily run (``videos.youtube``)."""

from __future__ import annotations

from django.db.models.signals import post_save

from builder.models import BuilderDocument, BuilderRelease
from tenant import celery as tenant_celery
from videos import texts
from videos.tasks import fetch_new_youtube_videos


def _look_up(video_ids: list[str]) -> None:
    """Queued for after the commit, so no save waits for YouTube or fails
    with it. A video taken out of a text is dropped by the daily refresh."""
    if video_ids:
        tenant_celery.dispatch_on_commit(
            fetch_new_youtube_videos, kwargs={"video_ids": video_ids}
        )


def look_up_videos_of_saved_row(sender, instance, **kwargs):
    if not kwargs.get("raw"):
        _look_up(texts.videos_of_row(instance))


def look_up_videos_of_saved_draft(sender, instance, **kwargs):
    if not kwargs.get("raw"):
        _look_up(
            texts.videos_of_document([instance.draft, instance.draft_i18n])
        )


def look_up_videos_of_new_release(sender, instance, **kwargs):
    """A rollback, a seed or a theme publishes content no draft held."""
    if not kwargs.get("raw"):
        _look_up(texts.videos_of_release(instance))


def connect() -> None:
    for model in texts.rich_text_columns():
        post_save.connect(
            look_up_videos_of_saved_row,
            sender=model,
            dispatch_uid=f"videos.look_up:{model._meta.label}",
        )
    post_save.connect(
        look_up_videos_of_saved_draft,
        sender=BuilderDocument,
        dispatch_uid="videos.look_up:builder_draft",
    )
    post_save.connect(
        look_up_videos_of_new_release,
        sender=BuilderRelease,
        dispatch_uid="videos.look_up:builder_release",
    )
