"""Queue the page builder's pages that a release changed.

Every publish, rollback and deletion of a page makes one ``BuilderRelease``
that names a version of every document, so what changed is what differs from
the release before it. A release of the same versions, and one that changes only
the theme, the header or the footer, queues nothing: no page's own content
moved.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from django import db
from django.db.models.signals import post_save

from builder import storefront
from builder.models import BuilderRelease, DocumentKind, kind_of_key
from indexnow.service import is_announced, is_enabled, queue_changed


@dataclass(frozen=True, slots=True)
class TemplatePage:
    """Where a page type is shown, and the store features it needs: it answers
    404 while one of them is off."""

    address: str
    features: tuple[str, ...] = ()


#: The page types that are announced. A page type that is not here is not: one
#: that lays out other records' pages has no address, and the storefront keeps
#: some out of search engines (``robots: false`` of ``/feedback``,
#: ``/gift-cards``, ``/search`` and ``/withdrawal``). Its catalogue says neither
#: that nor the features and the address (storefront #888).
ANNOUNCED = {
    "about": TemplatePage("/about"),
    "blog": TemplatePage("/blog", ("blog",)),
    "blog-categories": TemplatePage("/blog/categories", ("blog",)),
    "contact": TemplatePage("/contact"),
    "home": TemplatePage("/"),
    "loyalty-program": TemplatePage("/loyalty-program", ("loyalty",)),
    "offers": TemplatePage("/offers", ("promotions",)),
    "products": TemplatePage("/products", ("catalogue",)),
    "vision": TemplatePage("/vision"),
    "what-is-microlearning": TemplatePage("/what-is-microlearning"),
    "why-microlearning": TemplatePage("/why-microlearning"),
}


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


def _announced_address(
    name: str, catalogue: storefront.Catalogue
) -> str | None:
    """The address search engines are told of page *name* under, without a
    locale, or ``None`` for a page they are not told of."""
    if name in catalogue.templates:
        return (
            page.address
            if (page := ANNOUNCED.get(name)) is not None
            and all(is_announced(feature) for feature in page.features)
            else None
        )
    return f"/{name}" if catalogue.takes_page(name) else None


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
            for name in sorted(changed)
            if (address := _announced_address(name, catalogue)) is not None
        )
    )


post_save.connect(
    _queue_released,
    sender=BuilderRelease,
    dispatch_uid="indexnow.builder_released",
)
