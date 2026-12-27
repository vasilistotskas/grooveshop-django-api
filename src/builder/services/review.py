"""The catalogue a document is validated against, and what that finds.

Validation against the storefront's catalogue (refused when the storefront
cannot answer), what a stored copy that nobody validates again must still be (whole,
and made of blocks the storefront has), the catalogue as an AI app is offered it, and the
preview of unsaved working copies. Nothing here writes.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

from django import db
from django.conf import settings
from django.utils.translation import gettext as _

from builder import published, storefront, validation
from builder.anchors import AnchorPlaceUnknown, anchor_issues, with_anchor
from builder.errors import (
    DocumentInvalid,
    Issue,
    StorefrontUnavailableError,
    message_for,
)
from builder.models import BuilderDocument, BuilderVersion
from builder.services.access import VIEW_PERMISSION, require_permission
from builder.stored import Kept, block_types_of, kept_of, node_types
from core.storefront import StorefrontUnavailable
from core.utils.i18n import available_language_codes
from tenant import features
from tenant.membership import bound_tenant


def current_catalogue() -> storefront.Catalogue:
    try:
        return storefront.fetch_catalogue(db.connection.schema_name)
    except StorefrontUnavailable as exc:
        raise StorefrontUnavailableError() from exc


def offered_catalogue() -> dict[str, Any]:
    """What this store's documents are validated against, for an AI app
    that writes them: the storefront's catalogue as it answered it, less
    the blocks whose store feature is off or unknown here (a save refuses
    introducing one, ``feature_disabled`` / ``unknown_feature``; a stored
    one is kept), and the limits from settings that a document is held to,
    and its languages: the one a draft's settings are written in
    (``base``), those its ``i18n`` overlay may hold (``overlays``), the
    platform's, whatever the store's own default language, and those the
    store serves (``served``, ``Tenant.served_locales``): a text is written
    in ``base`` and in each served overlay, the other overlays may stay
    empty. Refused like a save
    when the storefront cannot answer."""
    catalogue = current_catalogue()

    def offered(raw: dict[str, Any]) -> bool:
        feature = raw.get("feature")
        if feature is None:
            return True
        try:
            return features.feature_on(feature)
        except KeyError:
            return False

    tenant = bound_tenant()
    assert tenant is not None
    return {
        "catalogue": {
            **catalogue.payload,
            "blocks": [
                raw for raw in catalogue.payload["blocks"] if offered(raw)
            ],
        },
        "limits": {
            "max_sections_per_document": (
                settings.BUILDER_MAX_SECTIONS_PER_DOCUMENT
            ),
            "max_blocks_per_node": settings.BUILDER_MAX_BLOCKS_PER_NODE,
            "max_depth": settings.BUILDER_MAX_DEPTH,
            "max_document_bytes": settings.BUILDER_MAX_DOCUMENT_BYTES,
        },
        "languages": {
            "base": settings.PARLER_DEFAULT_LANGUAGE_CODE,
            "overlays": sorted(
                available_language_codes()
                - {settings.PARLER_DEFAULT_LANGUAGE_CODE}
            ),
            "served": sorted(tenant.served_locales),
        },
    }


def issues_of(
    key: str,
    data: Any,
    i18n: Any,
    catalogue: storefront.Catalogue,
    *,
    kept: Kept,
) -> tuple[list[Issue], validation.Validated | None]:
    return validation.validate_document(
        key=key,
        data=data,
        i18n=i18n,
        catalogue=catalogue,
        feature_on=features.feature_on,
        kept=kept,
    )


def validated_of(
    key: str,
    data: Any,
    i18n: Any,
    catalogue: storefront.Catalogue,
    *,
    kept: Kept,
) -> validation.Validated:
    issues, validated = issues_of(key, data, i18n, catalogue, kept=kept)
    if validated is None:
        raise DocumentInvalid(issues)
    return validated


#: What is wrong with a stored copy: its document key, its data, a catalogue.
type Judge = Callable[[str, dict[str, Any], storefront.Catalogue], list[Issue]]


def retired_blocks(
    data: dict[str, Any], catalogue: storefront.Catalogue
) -> list[str]:
    """The block types of a stored document the storefront has no more. It
    draws nothing of them, and its editor does not open the document."""
    return sorted(
        {
            name
            for name in node_types(data).values()
            if catalogue.get(name) is None
        }
    )


def stored_issues(
    key: str, data: dict[str, Any], catalogue: storefront.Catalogue
) -> list[Issue]:
    """Why a stored copy of *key* can be neither released nor put back as the
    draft: its page's working part is missing, or it holds a block the
    storefront has no more. Nothing else of it is judged again: the storefront
    upgrades an older block when it renders."""
    return anchor_issues(key, data, catalogue) + [
        Issue(
            path="/sections",
            code="unknown_block_type",
            message=message_for("unknown_block_type", {"type": name}, ""),
            params={"type": name},
        )
        for name in retired_blocks(data, catalogue)
    ]


def _pinned() -> storefront.Catalogue:
    """The store's catalogue as this release of Django knows it. It decides,
    with no request, whether a stored copy may be at fault. Whether it is, is
    the storefront's to say: the one that serves may still be older than an
    anchor, and would refuse it, or newer than a block."""
    return storefront.pinned_catalogue(db.connection.schema_name)


def _suspect(
    documents: Iterable[tuple[str, dict[str, Any]]], judge: Judge
) -> list[tuple[str, dict[str, Any]]]:
    pinned = _pinned()
    return [(key, data) for key, data in documents if judge(key, data, pinned)]


def stored_versions(
    versions: Mapping[str, int],
) -> list[tuple[str, dict[str, Any]]]:
    """``(document key, data)`` of *versions* (a release's map): what
    :func:`stored_refusals` judges."""
    keys = {pk: key for key, pk in versions.items()}
    return [
        (keys[pk], data)
        for pk, data in BuilderVersion.objects.filter(pk__in=keys).values_list(
            "pk", "data"
        )
    ]


def stored_catalogue(
    documents: Iterable[tuple[str, dict[str, Any]]], judge: Judge
) -> storefront.Catalogue | None:
    """The store's catalogue when *judge* finds fault with one of *documents*
    by the pinned one, else ``None``: what :func:`stored_refusals` judges them
    against. It asks the storefront, so it is read before a transaction takes
    the release lock, like ``references.catalogue_for``."""
    return current_catalogue() if _suspect(documents, judge) else None


def stored_refusals(
    documents: Iterable[tuple[str, dict[str, Any]]],
    catalogue: storefront.Catalogue | None,
    judge: Judge,
) -> list[Issue]:
    """What *judge* (:func:`stored_issues` for a release) has against stored
    copies as they are. *catalogue* is :func:`stored_catalogue` of the same
    documents; with none, one at fault by the pinned catalogue cannot be judged
    and is refused as ``storefront_unavailable``."""
    suspect = _suspect(documents, judge)
    if not suspect:
        return []
    if catalogue is None:
        raise StorefrontUnavailableError()
    return [
        replace(issue, document=key)
        for key, data in suspect
        for issue in judge(key, data, catalogue)
    ]


def whole(
    key: str, data: dict[str, Any], catalogue: storefront.Catalogue | None
) -> dict[str, Any]:
    """*data*, a stored copy (or the empty document) about to become the draft
    of *key*, with its page's anchor when it lacks one: a draft without it
    could never be saved. One with a block the storefront has no more is
    refused: the editor could not open the page any more. The storefront is
    asked only then, unless the caller has its *catalogue*. One that does not
    say where the anchor goes is refused as ``storefront_unavailable``."""
    if not _suspect([(key, data)], stored_issues):
        return data
    catalogue = catalogue or current_catalogue()
    try:
        data = with_anchor(key, data, catalogue)
    except AnchorPlaceUnknown as exc:
        raise StorefrontUnavailableError() from exc
    if issues := stored_issues(key, data, catalogue):
        raise DocumentInvalid(issues)
    return data


def whole_version(
    version: BuilderVersion, catalogue: storefront.Catalogue | None
) -> validation.Validated:
    """What *version* holds, as the draft takes it (:func:`whole`), with what
    a version records of it. An anchor names no record, so ``refs`` stay."""
    data = whole(version.document.key, version.data, catalogue)
    if data is version.data:
        return validation.Validated(
            data=version.data,
            i18n=version.i18n,
            block_types=version.block_types,
            refs=version.refs,
            content_hash=version.content_hash,
            size_bytes=version.size_bytes,
        )
    payload = validation.encode(data, version.i18n)
    return validation.Validated(
        data=data,
        i18n=version.i18n,
        block_types=block_types_of(data),
        refs=version.refs,
        content_hash=hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
    )


def preview(
    user: Any,
    *,
    page_key: str,
    locale: str,
    copies: dict[str, tuple[Any, Any]],
) -> dict[str, Any] | None:
    """The page *page_key* as the public read would answer it if the
    editor's unsaved working copies *copies* (``{key: (draft, i18n)}``)
    were released now, resolved through ``published.preview``. Each copy is
    validated like a draft save (references are not checked, as on a save)
    and nothing is stored. ``None`` when the page does not exist."""
    require_permission(user, VIEW_PERMISSION)
    if len(copies) > settings.BUILDER_PREVIEW_MAX_DOCUMENTS:
        raise DocumentInvalid(
            [
                Issue(
                    path="/documents",
                    code="too_many_documents",
                    message=_(
                        "A preview can carry at most %(limit)s documents."
                    )
                    % {"limit": settings.BUILDER_PREVIEW_MAX_DOCUMENTS},
                )
            ]
        )
    sources: dict[str, published.Source] = {}
    if copies:
        catalogue = current_catalogue()
        stored = dict(
            BuilderDocument.objects.filter(key__in=copies).values_list(
                "key", "draft"
            )
        )
        problems: list[Issue] = []
        for key, (draft, i18n) in copies.items():
            issues, validated = issues_of(
                key,
                draft,
                i18n,
                catalogue,
                kept=kept_of(stored.get(key)),
            )
            problems.extend(replace(issue, document=key) for issue in issues)
            if validated is not None:
                sources[key] = published.Source(validated.data, validated.i18n)
        if problems:
            raise DocumentInvalid(problems)
    return published.preview(page_key, locale, sources)
