from django.core.validators import RegexValidator
from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.fields.url import WebURLField
from core.utils.embeds import YOUTUBE_PLAYER_ORIGIN, YOUTUBE_VIDEO_ID_LENGTH
from core.validators.url import WebURLValidator

# A length in the form YouTube gives, and not a zero one: ``PT4M13S``,
# ``P1DT2H``.
_DURATION = r"\AP(?=.*[1-9])(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+S)?)?\Z"


class EmbeddedVideo(models.Model):
    """A YouTube video a text of this store embeds, and whether YouTube says
    it is Made For Kids.

    One row for each video, whichever texts embed it (``videos.texts``),
    written only by ``videos.youtube``. While a store has a row, its privacy
    policy names YouTube (``page_config.legal_disclosures``). The status is a
    copy YouTube lets us keep for 30 days at most
    (``docs/youtube-videos.md``).
    """

    video_id = models.CharField(
        _("YouTube video ID"),
        max_length=YOUTUBE_VIDEO_ID_LENGTH,
        primary_key=True,
    )
    made_for_kids = models.BooleanField(
        _("Made For Kids"),
        null=True,
        help_text=_("Empty means not known, never no."),
    )
    checked_at = models.DateTimeField(
        _("Checked at"),
        null=True,
        db_index=True,
        help_text=_("When YouTube last answered about the video."),
    )
    seen_at = models.DateTimeField(
        _("Seen at"),
        help_text=_("When a text was last read that embeds the video."),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Embedded video")
        verbose_name_plural = _("Embedded videos")

    def __str__(self) -> str:
        return self.video_id


class YouTubeVideo(models.Model):
    """What YouTube says about a video a text of this store embeds.

    A copy YouTube lets us keep for 30 days at most, written only by
    ``videos.youtube``: a video with no row is one nothing is known about, or
    one a page must not describe (``docs/youtube-videos.md``).

    The validators are what the storefront's schema asks of the answer: a
    value it refused would take the whole post's page down. ``videos.youtube``
    runs them before every write.
    """

    video_id = models.CharField(
        _("YouTube video ID"),
        max_length=YOUTUBE_VIDEO_ID_LENGTH,
        primary_key=True,
    )
    name = models.TextField(_("Name"))
    description = models.TextField(_("Description"), blank=True, default="")
    thumbnail_url = WebURLField(
        _("Thumbnail URL"),
        max_length=500,
        validators=[WebURLValidator(schemes=["https"])],
    )
    published_at = models.DateTimeField(_("Published at"))
    # ISO 8601, as YouTube gives it (``PT4M13S``).
    duration = models.CharField(
        _("Duration"), max_length=32, validators=[RegexValidator(_DURATION)]
    )
    fetched_at = models.DateTimeField(_("Fetched at"), db_index=True)

    class Meta(TypedModelMeta):
        # Named by the blog, whose table it was: the release that moved the
        # model here ran beside the one before it, which reads this table.
        db_table = "blog_youtubevideo"
        verbose_name = _("YouTube video")
        verbose_name_plural = _("YouTube videos")

    def __str__(self):
        return f"{self.name} ({self.video_id})"

    @property
    def embed_url(self) -> str:
        """The player the storefront loads for the video."""
        return f"{YOUTUBE_PLAYER_ORIGIN}/embed/{self.video_id}"
