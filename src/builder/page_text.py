"""Plain-text extraction for released builder pages and templates.

``BuilderPageText`` mirrors the readable copy of every released ``page:*`` and
``template:*`` document in each language the store serves, extracted from the
pinned catalogue (``builder.storefront.pinned_catalogue``) so no release path
ever makes a live storefront HTTP call.

Rebuilt inside ``builder.services.publishing.create_release`` so every release path
(publish, publish_version, rollback, delete_page, release_again, scheduled
publish, seeding and theme install) keeps the table and Meilisearch in sync.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.conf import settings
from django.db import connection, transaction

from builder import pointers, published, storefront
from builder.models import (
    BuilderPageText,
    BuilderVersion,
    DocumentKind,
    kind_of_key,
)
from builder.services import releases
from builder.stored import VERSIONED_TYPE
from core.utils.html_text import visible_text
from core.utils.i18n import available_language_codes
from meili.batching import collect_reindex
from tenant.membership import bound_tenant
lazy from builder.services import publishing

_PAGE_KINDS = frozenset({DocumentKind.PAGE, DocumentKind.TEMPLATE})
_TITLE_MAX_LEN = 255


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _is_rich_text(
    concrete: tuple[str, ...], rich_patterns: tuple[tuple[str, ...], ...]
) -> bool:
    return any(pointers.matches(pattern, concrete) for pattern in rich_patterns)


def _format_text(value: str, *, rich: bool) -> str:
    if rich:
        return visible_text(value) or ""
    return _collapse(value)


def _collect_spec_text(
    node_settings: Any, spec: storefront.Spec, parts: list[str]
) -> None:
    if not isinstance(node_settings, Mapping):
        return
    rich_patterns = tuple(pointers.parse(p) for p in spec.rich_text)
    for pointer in spec.translatable:
        try:
            pattern = pointers.parse(pointer)
        except ValueError:
            continue
        for path, value in pointers.walk(node_settings, pattern):
            concrete = tuple(str(segment) for segment in path)
            if isinstance(value, str):
                text = _format_text(
                    value, rich=_is_rich_text(concrete, rich_patterns)
                )
                if text:
                    parts.append(text)
            elif isinstance(value, list):
                base_rich = _is_rich_text(concrete, rich_patterns)
                for index, item in enumerate(value):
                    if isinstance(item, str):
                        item_rich = base_rich or _is_rich_text(
                            (*concrete, str(index)), rich_patterns
                        )
                        text = _format_text(item, rich=item_rich)
                        if text:
                            parts.append(text)


def _walk_node(
    node: Any, catalogue: storefront.Catalogue, parts: list[str]
) -> None:
    if not isinstance(node, Mapping):
        return
    node_type = node.get("type")
    if isinstance(node_type, str):
        match = VERSIONED_TYPE.match(node_type)
        if match is not None:
            definition = catalogue.get(match.group(1))
            if definition is not None:
                _collect_spec_text(node.get("settings"), definition, parts)
    blocks = node.get("blocks")
    block_order = node.get("blockOrder")
    if isinstance(blocks, Mapping) and isinstance(block_order, list):
        for child_id in block_order:
            if child_id in blocks:
                _walk_node(blocks[child_id], catalogue, parts)


def _root_string(root_settings: Any, field: str) -> str:
    if not isinstance(root_settings, Mapping):
        return ""
    value = root_settings.get(field)
    if not isinstance(value, str):
        return ""
    return _collapse(value)


def extract(
    key: str,
    source: published.Source,
    locale: str,
    catalogue: storefront.Catalogue,
) -> tuple[str, str]:
    """Return ``(title, body)`` for one released page document in *locale*.

    Never raises on an unexpected settings shape.
    """
    name = key.partition(":")[2] or key
    try:
        resolved = published.resolve_document(key, source, locale)
    except KeyError, TypeError, ValueError, AttributeError:
        return name[:_TITLE_MAX_LEN], ""

    parts: list[str] = []
    root_settings = resolved.get("settings", {})
    kind = kind_of_key(key)
    if kind is not None and (root_spec := catalogue.roots.get(kind.value)):
        _collect_spec_text(root_settings, root_spec, parts)

    sections = resolved.get("sections")
    order = resolved.get("order")
    if isinstance(sections, Mapping) and isinstance(order, list):
        for section_id in order:
            if section_id in sections:
                _walk_node(sections[section_id], catalogue, parts)

    title = (
        _root_string(root_settings, "seoTitle")
        or _root_string(root_settings, "heading")
        or name
    )[:_TITLE_MAX_LEN]

    body_parts: list[str] = []
    for part in parts:
        if part == title:
            continue
        if body_parts and body_parts[-1] == part:
            continue
        body_parts.append(part)
    body = "\n".join(body_parts)[: settings.BUILDER_PAGE_TEXT_MAX_CHARS]
    return title, body


def _locales() -> tuple[str, ...]:
    """Languages to extract: the bound store's ``served_locales`` intersected
    with the platform's available languages, or all available languages when
    no store is bound."""
    available = available_language_codes()
    tenant = bound_tenant()
    if tenant is not None and (served := getattr(tenant, "served_locales", ())):
        matched = tuple(code for code in served if code in available)
        if matched:
            return matched
    return tuple(sorted(available))


def rebuild(versions: dict[str, int]) -> None:
    """Sync ``BuilderPageText`` to the released pages/templates in *versions*."""
    page_keys = {
        key: version_id
        for key, version_id in versions.items()
        if kind_of_key(key) in _PAGE_KINDS
    }

    existing = {
        (row.document_key, row.language_code): row
        for row in BuilderPageText.objects.all()
    }

    wanted: dict[tuple[str, str], tuple[str, str, str, str]] = {}
    catalogue_hash = ""
    if page_keys:
        by_version_id = {
            version.pk: version
            for version in BuilderVersion.objects.filter(
                pk__in=page_keys.values()
            ).select_related("document")
        }
        catalogue = storefront.pinned_catalogue(connection.schema_name)
        catalogue_hash = catalogue.hash
        locales = _locales()
        for key, version_id in page_keys.items():
            version = by_version_id.get(version_id)
            if version is None:
                continue
            kind = kind_of_key(key)
            if kind is None:
                continue
            name = key.partition(":")[2]
            source = published.Source.of(version)
            for locale in locales:
                title, body = extract(key, source, locale, catalogue)
                if not body.strip():
                    continue
                wanted[key, locale] = (name, kind.value, title, body)

    stale_pks = [row.pk for key, row in existing.items() if key not in wanted]
    hash_only_pks: list[int] = []

    with collect_reindex():
        for (doc_key, locale), (
            name,
            source_kind,
            title,
            body,
        ) in wanted.items():
            row = existing.get((doc_key, locale))
            if row is None:
                BuilderPageText(
                    document_key=doc_key,
                    name=name,
                    source=source_kind,
                    language_code=locale,
                    title=title,
                    body=body,
                    catalogue_hash=catalogue_hash,
                ).save()
            elif (row.name, row.source, row.title, row.body) != (
                name,
                source_kind,
                title,
                body,
            ):
                row.name = name
                row.source = source_kind
                row.title = title
                row.body = body
                row.catalogue_hash = catalogue_hash
                row.save()
            elif row.catalogue_hash != catalogue_hash:
                hash_only_pks.append(row.pk)

        if stale_pks:
            BuilderPageText.objects.filter(pk__in=stale_pks).delete()

    if hash_only_pks:
        BuilderPageText.objects.filter(pk__in=hash_only_pks).update(
            catalogue_hash=catalogue_hash
        )


def rebuild_if_stale() -> bool:
    """Rebuild ``BuilderPageText`` for the current store when its rows were
    not built from the current pinned catalogue.

    Runs under the release lock so it cannot interleave with a publish, and
    returns ``True`` when a rebuild ran, ``False`` when every row already
    carries the current catalogue hash (or there are no released pages).
    """
    with transaction.atomic():
        publishing.lock_release_sequence()
        catalogue = storefront.pinned_catalogue(connection.schema_name)
        hashes = set(
            BuilderPageText.objects.values_list(
                "catalogue_hash", flat=True
            ).distinct()
        )
        if hashes == {catalogue.hash}:
            return False
        versions = releases.published_versions()
        if not hashes and not any(
            kind_of_key(key) in _PAGE_KINDS for key in versions
        ):
            return False
        rebuild(versions)
        return True
