from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.fields.url import WebURLField
from core.utils.embeds import YOUTUBE_PLAYER_ORIGIN, YOUTUBE_VIDEO_ID_LENGTH


class YouTubeVideo(models.Model):
    """What YouTube says about a video a post of this store embeds.

    A copy YouTube lets us keep for 30 days at most, written only by
    ``blog.youtube``: a video with no row is one nothing is known about, or
    one a page must not describe (``docs/blog-videos.md``).
    """

    video_id = models.CharField(
        _("YouTube video ID"),
        max_length=YOUTUBE_VIDEO_ID_LENGTH,
        primary_key=True,
    )
    name = models.TextField(_("Name"))
    description = models.TextField(_("Description"), blank=True, default="")
    thumbnail_url = WebURLField(_("Thumbnail URL"), max_length=500)
    published_at = models.DateTimeField(_("Published at"))
    # ISO 8601, as YouTube gives it (``PT4M13S``).
    duration = models.CharField(_("Duration"), max_length=32)
    fetched_at = models.DateTimeField(_("Fetched at"), db_index=True)

    class Meta(TypedModelMeta):
        verbose_name = _("YouTube video")
        verbose_name_plural = _("YouTube videos")

    def __str__(self):
        return f"{self.name} ({self.video_id})"

    @property
    def embed_url(self) -> str:
        """The player the storefront loads for the video."""
        return f"{YOUTUBE_PLAYER_ORIGIN}/embed/{self.video_id}"
