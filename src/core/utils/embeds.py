"""Which YouTube videos a rich text embeds.

The same reading as ``parseYouTubeEmbed`` in the storefront's
``shared/utils/embeds.ts``, which draws those videos: change them together.
"""

import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

#: The one origin the storefront plays a YouTube video from, whichever its
#: author wrote.
YOUTUBE_PLAYER_ORIGIN = "https://www.youtube-nocookie.com"

#: The origins an author's YouTube ``<iframe>`` may name. TinyMCE emits
#: ``youtube-nocookie`` in privacy-enhanced mode, so both are needed or
#: embeds depend on an editor toggle.
YOUTUBE_EMBED_ORIGINS = frozenset(
    {"https://www.youtube.com", YOUTUBE_PLAYER_ORIGIN}
)

#: The length of every YouTube video id: 11 URL-safe base64 characters.
YOUTUBE_VIDEO_ID_LENGTH = 11
_VIDEO_ID = re.compile(rf"[\w-]{{{YOUTUBE_VIDEO_ID_LENGTH}}}", re.ASCII)
# A playlist's embed path, which happens to have an id's shape.
_PLAYLIST = "videoseries"


def url_origin(url: str) -> str:
    """The ``scheme://host`` of ``url``, for comparing with a listed origin.

    The parsed origin, never a substring: ``youtube.com`` in
    ``https://youtube.com.evil.example/`` or in a query string must not
    pass. A ``netloc`` carrying userinfo (``https://www.youtube.com@evil``)
    cannot equal a listed origin either.
    """
    parts = urlsplit(url.strip())
    return f"{parts.scheme}://{parts.netloc.lower()}"


def youtube_video_id(src: str) -> str | None:
    """The video a YouTube ``/embed/<id>`` frame plays, or ``None`` for any
    other address: another origin, a playlist, or an id that is not one."""
    if url_origin(src) not in YOUTUBE_EMBED_ORIGINS:
        return None
    match urlsplit(src.strip()).path.split("/"):
        case ["", "embed", video_id, *_] if (
            video_id != _PLAYLIST and _VIDEO_ID.fullmatch(video_id)
        ):
            return video_id
    return None


class _YouTubeFrames(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # A dict for its order: each video once, where it first stands.
        self.video_ids: dict[str, None] = {}

    def handle_starttag(self, tag, attrs):
        if tag != "iframe":
            return
        video_id = youtube_video_id(dict(attrs).get("src") or "")
        if video_id:
            self.video_ids.setdefault(video_id)


def youtube_video_ids(html: str | None) -> list[str]:
    """The YouTube videos ``html`` embeds, each once, in reading order."""
    # A list reads every row's text here, and few hold a frame to parse for.
    if not html or "<iframe" not in html.lower():
        return []
    parser = _YouTubeFrames()
    parser.feed(html)
    parser.close()
    return list(parser.video_ids)
