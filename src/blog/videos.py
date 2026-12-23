"""The videos a blog post describes to a search engine (schema.org
``VideoObject``). What is known about them is ``videos.youtube``'s."""

from __future__ import annotations

from blog.models.post import BlogPost
from core.utils.embeds import youtube_video_ids
from core.utils.i18n import active_language_code, store_language
from core.utils.sanitize import has_visible_content
from videos import youtube
from videos.models import YouTubeVideo


def videos_of(post: BlogPost) -> list[YouTubeVideo]:
    """The videos of the body a reader of ``post`` gets, in its order,
    without those nothing is known about."""
    video_ids = youtube_video_ids(_body_shown(post))
    if not video_ids:
        return []
    known = youtube.details_in_time().in_bulk(video_ids)
    return [known[video_id] for video_id in video_ids if video_id in known]


def _body_shown(post: BlogPost) -> str | None:
    """The body in the language asked for. A post not written in it shows in
    the store's language, else in any it has: the storefront's rule
    (``extractTranslated``, ``app/utils/translate.ts``)."""
    written = {
        translation.language_code: translation
        for translation in post.translations.all()
        if any(
            has_visible_content(getattr(translation, field))
            for field in translation.get_translated_fields()
        )
    }
    for language in (active_language_code(), store_language(), *written):
        if language in written:
            return written[language].body
    return None
