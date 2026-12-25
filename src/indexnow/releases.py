"""Queue the page builder's pages that a release changed.

Every publish, rollback and deletion of a page makes one ``BuilderRelease``
that names a version of every document, so what changed is what differs from
the release before it. A release of the same versions, and one that changes only
the theme, the header or the footer, queues nothing: no page's own content
moved.
"""

from __future__ import annotations

from collections.abc import Mapping

from django import db
from django.db.models.signals import post_save

from builder import storefront
from builder.models import BuilderRelease, DocumentKind, kind_of_key
from indexnow.service import is_announced, is_enabled, queue_changed

#: The pages the storefront keeps out of search engines (``robots: false`` of
#: its routes); its catalogue does not say so.
NOT_INDEXED = frozenset({"feedback", "withdrawal"})

#: The pages that answer 404 while a store feature is off.
FEATURES = {"blog": "blog", "products": "catalogue"}


def _pages(versions: Mapping[str, int]) -> dict[str, int]:
    """The version each page is drawn from, by the page's name. The store's
    own ``page:`` stands before a ``template:`` of the same name, as the
    public read has it (``builder.published``)."""
    pages: dict[str, int] = {}
    for key, version in versions.items():
        name = storefront.page_type_of(key)
        if name is not None and (
            name not in pages or kind_of_key(key) is DocumentKind.PAGE
        ):
            pages[name] = version
    return pages


def _queue_released(
    sender: type[BuilderRelease],
    instance: BuilderRelease,
    created: bool,
    **kwargs,
) -> None:
    if not created or not is_enabled():
        return
    previous = (
        BuilderRelease.objects.filter(number__lt=instance.number)
        .order_by("-number")
        .values_list("versions", flat=True)
        .first()
    )
    changed = {
        name
        for name, _version in _pages(previous or {}).items()
        ^ _pages(instance.versions).items()
    }
    catalogue = storefront.pinned_catalogue(db.connection.schema_name)
    queue_changed(
        *(
            address
            for name in sorted(changed - NOT_INDEXED)
            if (address := catalogue.page_address(name)) is not None
            and (name not in FEATURES or is_announced(FEATURES[name]))
        )
    )


post_save.connect(
    _queue_released,
    sender=BuilderRelease,
    dispatch_uid="indexnow.builder_released",
)
