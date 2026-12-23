"""The storefront's reading of a YouTube embed (``parseYouTubeEmbed``,
``test/unit/shared/utils/embeds.spec.ts`` there), held on this side."""

import pytest

from core.utils.embeds import youtube_video_id, youtube_video_ids
from core.utils.sanitize import EMBED_IFRAME_ORIGINS, sanitize_html
from tests.utils.youtube import OTHER_VIDEO, VIDEO, embed


@pytest.mark.parametrize(
    "src",
    [
        f"https://www.youtube.com/embed/{VIDEO}?feature=shared",
        f"https://www.youtube-nocookie.com/embed/{VIDEO}?start=30",
        f"https://www.youtube.com/embed/{VIDEO}/",
        f"HTTPS://WWW.YouTube.com/embed/{VIDEO}#x",
    ],
)
def test_reads_the_video_of_either_embed_origin(src):
    assert youtube_video_id(src) == VIDEO


@pytest.mark.parametrize(
    "src",
    [
        "https://www.youtube.com/embed/videoseries?list=PL123",
        f"https://www.youtube.com/watch?v={VIDEO}",
        f"https://www.youtube.com/v/{VIDEO}",
        "https://www.youtube.com/embed/short",
        f"https://www.youtube.com/embed/{VIDEO}x",
        "https://www.youtube.com/embed/ελληνικάαα1",
        "https://www.youtube.com/embed",
        "https://www.youtube.com/",
        "https://player.vimeo.com/video/76979871",
        f"https://youtube.com.evil.example/embed/{VIDEO}",
        f"https://www.youtube.com@evil.example/embed/{VIDEO}",
        f"http://www.youtube.com/embed/{VIDEO}",
        f"/embed/{VIDEO}",
        "not a url",
        "",
    ],
)
def test_is_none_for_anything_that_is_not_one_video(src):
    assert youtube_video_id(src) is None


def test_lists_each_video_of_a_saved_body_once_in_reading_order():
    html = sanitize_html(
        "<h2>One</h2>"
        + embed(OTHER_VIDEO, query="?start=5&rel=0")
        + '<iframe src="https://player.vimeo.com/video/76979871"></iframe>'
        + embed(VIDEO, origin="https://www.youtube-nocookie.com")
        + embed(OTHER_VIDEO)
        + f'<p><a href="https://www.youtube.com/embed/{VIDEO[::-1]}">x</a></p>'
    )

    assert youtube_video_ids(html) == [OTHER_VIDEO, VIDEO]


@pytest.mark.parametrize("html", [None, "", "<p>text</p>", "<iframe></iframe>"])
def test_lists_nothing_for_a_body_without_a_video(html):
    assert youtube_video_ids(html) == []


def test_the_policy_keeps_the_players_the_storefront_frames():
    assert (
        frozenset(
            {
                "https://www.youtube.com",
                "https://www.youtube-nocookie.com",
                "https://player.vimeo.com",
            }
        )
        == EMBED_IFRAME_ORIGINS
    )
