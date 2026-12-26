"""What a document points at, and whether it still exists.

A setting the catalogue marks as a reference stores an id, never a copy:
a product id, a category id, a page slug, a media id. The
storefront resolves it at render and shows an empty state for a target
that is gone, so a dangling reference never breaks a page, but publishing
one is refused (``check_exists``): a merchant must not release a block
that points at nothing.

``BuilderReference`` is the same information for the CURRENT release as a
table, so the product, category and page admins can say where a thing is
used before it is deleted.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from functools import partial
from typing import Any

from django.db import transaction
from django.db.models import QuerySet

from blog.models.category import BlogCategory
from blog.models.post import BlogPost
from builder.errors import StorefrontUnavailableError
from builder.models import (
    BuilderDocument,
    BuilderReference,
    BuilderVersion,
    DocumentKind,
    MediaAsset,
    ReferenceKind,
)
from core.utils.ids import MAX_ID
from page_config.models import ContentPage
from product.models.category import ProductCategory
from product.models.product import Product
from promotion.models import Promotion
from user.models.subscription import SubscriptionTopic

# The services import this module (through the validation): resolved on use.
lazy from builder.services.review import current_catalogue
lazy from builder.storefront import Catalogue

#: ``{kind: {target id: [node pointers]}}``, what a version records.
Refs = dict[str, dict[str, list[str]]]


#: The kind of a target that is no record but a node of the document itself
#: (``builder.windows``). ``refs`` hold one only where it is not there.
WINDOW = "window"

_MAX_NAME = 64  # a page or content page slug, as ``BuilderReference.target``


def accepts_value(kind: str, value: Any) -> bool:
    """Whether ``value`` has the shape of a ``kind`` reference: a numeric
    id for every record but a page and a content page, which are a
    non-empty name. ``False`` for a kind that is not one."""
    if kind not in ReferenceKind.values:
        return False
    if kind in {
        ReferenceKind.PRODUCT,
        ReferenceKind.CATEGORY,
        ReferenceKind.BLOG_CATEGORY,
        ReferenceKind.BLOG_POST,
        ReferenceKind.TOPIC,
        ReferenceKind.PROMOTION,
        ReferenceKind.MEDIA,
    }:
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 0 < value <= MAX_ID
        )
    return isinstance(value, str) and 0 < len(value) <= _MAX_NAME


def _products() -> QuerySet[Any]:
    return Product.objects.active()


def _categories() -> QuerySet[Any]:
    return ProductCategory.objects.filter(active=True)


def _blog_categories() -> QuerySet[Any]:
    return BlogCategory.objects.all()


def _blog_posts() -> QuerySet[Any]:
    """A post the public blog shows: published, not scheduled for later."""
    return BlogPost.objects.published()


def _topics() -> QuerySet[Any]:
    """A topic the newsletter form may subscribe a visitor to."""
    return SubscriptionTopic.objects.newsletters()


def _promotions() -> QuerySet[Any]:
    """An offer whose code a page may show. A page names the offer, never a
    code, so a personal, single-use or switched-off code cannot be on one."""
    return Promotion.objects.live().with_public_code()


def _content_pages() -> QuerySet[Any]:
    """A content page (a policy, an info page), in any state: a menu may
    link a page before the store publishes it."""
    return ContentPage.objects.all()


def catalogue_for(refs: Refs) -> Catalogue | None:
    """The store's catalogue when ``refs`` name a page, else ``None``: what
    ``missing`` judges them against. It asks the storefront, so it is read
    before a transaction takes the release lock."""
    return current_catalogue() if ReferenceKind.PAGE in refs else None


def _pages() -> QuerySet[Any]:
    return _pages_with_an_address(current_catalogue())


def _pages_with_an_address(catalogue: Catalogue) -> QuerySet[Any]:
    """A page is named by its key: the store's ``page:<key>`` document or
    the ``template:<key>`` of a fixed page type (home, about, ...), draft
    or released. Whether it is released is the storefront's to check when
    it renders the link.

    A page type the store's catalogue lists under
    ``templatesWithoutAddress`` (a template every blog post draws) has no
    address of its own, so no link names it under either key."""
    names = catalogue.templates_without_address
    return BuilderDocument.objects.filter(
        kind__in=[DocumentKind.PAGE, DocumentKind.TEMPLATE]
    ).exclude(
        key__in=[
            f"{kind}:{name}"
            for name in names
            for kind in (DocumentKind.PAGE, DocumentKind.TEMPLATE)
        ]
    )


#: The rows each kind of reference may point at: THE existence rule, shared
#: by the publish check, the link resolution and the editor's pickers.
VISIBLE: dict[str, Callable[[], QuerySet[Any]]] = {
    ReferenceKind.PRODUCT: _products,
    ReferenceKind.CATEGORY: _categories,
    ReferenceKind.BLOG_CATEGORY: _blog_categories,
    ReferenceKind.BLOG_POST: _blog_posts,
    ReferenceKind.CONTENT_PAGE: _content_pages,
    ReferenceKind.PAGE: _pages,
    ReferenceKind.TOPIC: _topics,
    ReferenceKind.PROMOTION: _promotions,
}

#: The field a kind of reference is named by in the store (everything else
#: is a numeric primary key).
_BY_FIELD = {ReferenceKind.CONTENT_PAGE: "slug"}


def _existing_by_key(kind: str, targets: set[str]) -> set[str]:
    field = _BY_FIELD.get(kind, "pk")
    wanted = targets if field != "pk" else [int(t) for t in targets]
    return {
        str(value)
        for value in VISIBLE[kind]()
        .filter(**{f"{field}__in": wanted})
        .values_list(field, flat=True)
    }


def _existing_pages(targets: set[str], catalogue: Catalogue) -> set[str]:
    keys = {
        key
        for target in targets
        for key in (
            f"{DocumentKind.PAGE}:{target}",
            f"{DocumentKind.TEMPLATE}:{target}",
        )
    }
    return {
        key.partition(":")[2]
        for key in _pages_with_an_address(catalogue)
        .filter(key__in=keys)
        .values_list("key", flat=True)
    }


def _existing_media(targets: set[str]) -> set[str]:
    return {
        str(pk)
        for pk in MediaAsset.objects.filter(
            pk__in=[int(t) for t in targets]
        ).values_list("pk", flat=True)
    }


#: Every kind but a page, which needs the catalogue too.
_EXISTS: dict[str, Callable[[set[str]], set[str]]] = {
    **{
        kind: partial(_existing_by_key, kind)
        for kind in VISIBLE
        if kind != ReferenceKind.PAGE
    },
    ReferenceKind.MEDIA: _existing_media,
}


def missing(refs: Refs, catalogue: Catalogue | None) -> dict[str, set[str]]:
    """The targets of ``refs`` that do not exist in this store, by kind.
    One query per kind, whatever the number of references. *catalogue* is
    ``catalogue_for(refs)``: references to a page with none are refused as
    ``storefront_unavailable``."""
    gone: dict[str, set[str]] = {}
    for kind, targets in refs.items():
        if kind == WINDOW:
            gone[kind] = set(targets)
            continue
        if kind == ReferenceKind.PAGE:
            if catalogue is None:
                raise StorefrontUnavailableError()
            existing = _existing_pages(set(targets), catalogue)
        elif kind in _EXISTS:
            existing = _EXISTS[kind](set(targets))
        else:
            # A query kind names a facet of a list, not a record.
            continue
        if absent := set(targets) - existing:
            gone[kind] = absent
    return gone


def merge(refs: Iterable[tuple[str, str, str]]) -> Refs:
    out: dict[str, dict[str, list[str]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for kind, target, pointer in refs:
        out[kind][target].append(pointer)
    return {kind: dict(targets) for kind, targets in out.items()}


def rebuild_index(versions: dict[str, int]) -> None:
    """Replace ``BuilderReference`` with what the release's versions
    point at. ``versions`` is the release map ``{document key: version id}``."""
    rows = [
        BuilderReference(
            kind=kind, target=target, document=key, node_path=pointer
        )
        for key, refs in BuilderVersion.objects.filter(
            pk__in=versions.values()
        ).values_list("document__key", "refs")
        for kind, targets in refs.items()
        for target, pointers in targets.items()
        for pointer in pointers
    ]
    with transaction.atomic():
        BuilderReference.objects.all().delete()
        BuilderReference.objects.bulk_create(rows)


def used_by(kind: str, target: str | int) -> list[str]:
    """Keys of the documents of the current release that use a thing."""
    return sorted(
        set(
            BuilderReference.objects.filter(
                kind=kind, target=str(target)
            ).values_list("document", flat=True)
        )
    )


#: The kinds whose links the storefront turns into a path, and what names
#: that path: a product's, category's, post's and blog category's slug.
LINK_TARGET_KINDS = (
    ReferenceKind.PRODUCT,
    ReferenceKind.CATEGORY,
    ReferenceKind.BLOG_POST,
    ReferenceKind.BLOG_CATEGORY,
)


def link_targets(
    ids: dict[ReferenceKind, set[int]],
) -> dict[ReferenceKind, dict[str, str]]:
    """``{kind: {id: slug}}`` for the ids that exist and are visible: the
    same rule as the existence checks above, so what a publish accepted
    resolves here. An id that is missing, inactive or unpublished is
    absent. One query per kind asked about."""
    return {
        kind: {
            str(pk): slug
            for pk, slug in VISIBLE[kind]()
            .filter(pk__in=wanted)
            .values_list("pk", "slug")
        }
        for kind, wanted in ids.items()
    }
