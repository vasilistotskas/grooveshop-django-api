"""Where a post stands in its series, as one caller sees it."""

from dataclasses import dataclass

from blog.models.post import BlogPost, BlogPostTranslation
from core.utils.i18n import available_language_codes


@dataclass(frozen=True)
class SeriesPart:
    """What a link to another part shows."""

    id: int
    slug: str
    #: ``{language: {"title": ...}}``.
    translations: dict[str, dict[str, str]]


@dataclass(frozen=True)
class SeriesPlace:
    """``position`` and ``total`` count only the parts the caller may see, so
    a draft or scheduled part neither shows nor leaves a gap."""

    id: int
    translations: object
    position: int
    total: int
    previous: SeriesPart | None
    next: SeriesPart | None


def series_place(post: BlogPost, user) -> SeriesPlace | None:
    """The place of *post*, or ``None`` for a post outside a series. *post* is
    one *user* could see when it was read."""
    series = post.series
    if series is None:
        return None
    ids = list(
        BlogPost.objects.filter(series=series)
        .visible_to(user)
        .order_by("series_position")
        .values_list("pk", flat=True)
    )
    if post.pk not in ids:
        # Unpublished, or moved to another series, since it was read.
        return None
    index = ids.index(post.pk)
    previous_id = ids[index - 1] if index else None
    next_id = ids[index + 1] if index + 1 < len(ids) else None
    parts = _parts([pk for pk in (previous_id, next_id) if pk is not None])
    return SeriesPlace(
        id=series.pk,
        translations=series.translations,
        position=index + 1,
        total=len(ids),
        previous=parts.get(previous_id),
        next=parts.get(next_id),
    )


def _parts(ids: list[int]) -> dict[int, SeriesPart]:
    """The slug and titles of the posts *ids*, and none of their bodies.
    Read as values: parler cannot load a translation with deferred fields."""
    titles: dict[int, dict[str, dict[str, str]]] = {pk: {} for pk in ids}
    for row in BlogPostTranslation.objects.filter(
        master_id__in=ids, language_code__in=available_language_codes()
    ).values("master_id", "language_code", "title"):
        titles[row["master_id"]][row["language_code"]] = {"title": row["title"]}
    return {
        pk: SeriesPart(id=pk, slug=slug, translations=titles[pk])
        for pk, slug in BlogPost.objects.filter(pk__in=ids).values_list(
            "pk", "slug"
        )
    }
