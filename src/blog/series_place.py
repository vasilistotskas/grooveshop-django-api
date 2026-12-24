"""Where a post stands in its series, as one caller sees it."""

from dataclasses import dataclass

from blog.models.post import BlogPost


@dataclass(frozen=True)
class SeriesPlace:
    """``position`` and ``total`` count only the parts the caller may see, so
    a draft or scheduled part neither shows nor leaves a gap."""

    id: int
    translations: object
    position: int
    total: int
    previous: BlogPost | None
    next: BlogPost | None


def series_place(post: BlogPost, user) -> SeriesPlace | None:
    """The place of *post*, or ``None`` for a post outside a series.
    *post* is one *user* may see."""
    series = post.series
    if series is None:
        return None
    parts = list(
        BlogPost.objects.filter(series=series)
        .visible_to(user)
        .order_by("series_position")
        .with_translations()
    )
    index = next(i for i, part in enumerate(parts) if part.pk == post.pk)
    return SeriesPlace(
        id=series.pk,
        translations=series.translations,
        position=index + 1,
        total=len(parts),
        previous=parts[index - 1] if index else None,
        next=parts[index + 1] if index + 1 < len(parts) else None,
    )
