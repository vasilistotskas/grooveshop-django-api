"""Check a document against the storefront's catalogue and this store.

Two kinds of rule meet here. What the storefront owns is the catalogue:
which block types exist, each type's settings schema, where a type may
go, its limits and which settings are translatable or references; Django
checks it with ``jsonschema`` against its copy (``builder.storefront``).
What only Django knows is added on top: the references exist in this
store's schema, a feature-gated block's feature is on for this store, the
store's limits, and rich text goes through the sanitiser policy.

A document is ``{sections: {id: node}, order: [id]}`` and a node is
``{type: "name@version", disabled?, settings, blocks?, blockOrder?}``.
Every problem is an :class:`~builder.errors.Issue` with a JSON pointer
into what the client sent and a stable code; all of them are collected, so
an editor can mark every field at once.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext as _

from builder import contrast, data_sources, pointers, references, windows
from builder.anchors import anchor_issues
from builder.errors import (
    InvalidCatalogueError,
    Issue,
    message_for,
    per_language,
)
from builder.forms import form_issues
from builder.icons import UnknownIcon
from builder.models import DocumentKind, kind_of_key
from builder.stored import VERSIONED_TYPE, Kept
from builder.storefront import (
    KIND_BLOCK,
    KIND_SECTION,
    NODE_ID_MAX_LENGTH,
    BlockDefinition,
    Catalogue,
    Spec,
    page_type_of,
    static_child_id,
)
from core.fields.rich_text import validate_rich_text
from core.utils.i18n import available_language_codes
from core.utils.rich_text_images import record_natural_sizes
from core.utils.sanitize import sanitize_html

NODE_ID = re.compile(rf"^[A-Za-z0-9_-]{{1,{NODE_ID_MAX_LENGTH}}}$")
NODE_KEYS = frozenset({"type", "disabled", "settings", "blocks", "blockOrder"})
DOCUMENT_KEYS = frozenset({"settings", "sections", "order"})

#: The node id the overlay uses for a document's root settings. Node ids
#: never contain ``@``, so it cannot clash with one.
DOCUMENT_NODE = "@document"

#: The ``groups`` entry a block names to be allowed in the theme document.
THEME_GROUP = DocumentKind.THEME.value


@dataclass(frozen=True, slots=True)
class Validated:
    """A document that passed: what to store, and what it derives."""

    data: dict[str, Any]
    i18n: dict[str, Any]
    block_types: list[str]
    refs: references.Refs
    content_hash: str
    size_bytes: int


def encode(data: Any, i18n: Any) -> bytes:
    """The one canonical serialisation of a document, for its hash and its
    size."""
    return json.dumps(
        [data, i18n],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()


@dataclass(slots=True)
class Walk:
    catalogue: Catalogue
    kind: DocumentKind
    key: str
    feature_on: Callable[[str], bool]
    kept: Kept
    issues: list[Issue] = field(default_factory=list)
    seen_ids: set[str] = field(default_factory=set)
    #: node id -> (definition, concrete path of its settings)
    nodes: dict[str, tuple[Spec, pointers.Path]] = field(default_factory=dict)
    block_types: set[str] = field(default_factory=set)
    refs: list[tuple[str, str, str]] = field(default_factory=list)
    #: The nodes of this document its settings name (``builder.windows``).
    node_targets: list[windows.NodeTarget] = field(default_factory=list)
    #: How many lists the document asks for (``dataLimits.maxQueriesPerDocument``).
    queries: int = 0
    per_type: dict[str, list[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    #: Each feature asked about, so a document asks once per feature.
    features: dict[str, bool] = field(default_factory=dict)

    def add(
        self,
        path: str,
        code: str,
        message: str,
        params: dict[str, str] | None = None,
    ) -> None:
        self.issues.append(
            Issue(path=path, code=code, message=message, params=params)
        )


def _is_permutation(order: Any, keys: Any) -> bool:
    return (
        isinstance(order, list)
        and all(isinstance(item, str) for item in order)
        and len(order) == len(set(order))
        and set(order) == set(keys)
    )


def _placement_allowed(
    definition: BlockDefinition, kind: DocumentKind, key: str
) -> bool:
    """Whether a section of this type may sit at the top of the document.

    A block restricted to groups lives only in those groups, and the theme
    is the group ``theme``; a block restricted to templates lives only in
    those (a page is the template ``page``); a block that names neither
    goes in any template or page. A page's anchor goes on that page under
    either of its keys (``Catalogue.anchor_of``). What else a group takes is
    the catalogue's to say (``Catalogue.group_takes``).
    """
    name = key.partition(":")[2]
    if kind is DocumentKind.THEME:
        return THEME_GROUP in (definition.groups or ())
    if kind is DocumentKind.GROUP:
        return name in (definition.groups or ())
    template = "page" if kind is DocumentKind.PAGE else name
    if name in definition.anchor_of:
        return True
    if definition.templates is not None:
        return template in definition.templates
    return definition.groups is None


def _feature_enabled(walk: Walk, feature: str) -> bool | None:
    """``None`` when the catalogue names a feature this store has no
    table row for."""
    if feature not in walk.features:
        try:
            walk.features[feature] = walk.feature_on(feature)
        except KeyError:
            return None
    return walk.features[feature]


def _schema_problems(
    walk: Walk, definition: Spec, settings_: Any
) -> Iterator[tuple[pointers.Path, Issue]]:
    """All the catalogue's schema refuses in *settings_*, each with its path
    there. An icon that does not exist is its own problem, unless the page
    holds the name already (``Kept``) or it has not the shape of a name,
    which the schema says at the same place."""
    errors = [
        (tuple(error.absolute_path), error)
        for error in definition.validator.iter_errors(settings_)
    ]
    misshapen = {
        path for path, e in errors if not isinstance(e.cause, UnknownIcon)
    }
    for path, error in sorted(errors, key=lambda e: [str(p) for p in e[0]]):
        where, icon = pointers.format_path(path), error.cause
        if not isinstance(icon, UnknownIcon):
            yield path, Issue(where, "invalid_settings", error.message)
        elif path not in misshapen and icon.name not in walk.kept.icons:
            params = {"icon": icon.name}
            yield (
                path,
                Issue(where, "unknown_icon", icon.message(), params=params),
            )


def _check_schema(
    walk: Walk, definition: Spec, settings_: Any, base: str
) -> None:
    walk.issues += [
        replace(issue, path=f"{base}{issue.path}")
        for _path, issue in _schema_problems(walk, definition, settings_)
    ]


def _sanitise_rich_text(
    walk: Walk, definition: Spec, settings_: Any, base: str
) -> None:
    """Hold every rich text setting to the policy: refuse what it would
    lose, store what it leaves (``core.fields.rich_text.RichTextField``)."""
    for pattern in definition.rich_text:
        for path, value in pointers.walk(settings_, pointers.parse(pattern)):
            if not isinstance(value, str):
                continue
            where = f"{base}{pointers.format_path(path)}"
            try:
                validate_rich_text(value)
            except DjangoValidationError as exc:
                for error in exc.error_list:
                    walk.add(where, "unsupported_markup", error.messages[0])
                continue
            pointers.set_at(
                settings_, path, record_natural_sizes(sanitize_html(value))
            )


def collect_references(
    walk: Walk,
    definition: Spec,
    settings_: Any,
    base: str,
) -> None:
    for pattern, kind in definition.refs.items():
        for path, value in pointers.walk(settings_, pointers.parse(pattern)):
            if value is None:
                continue
            where = f"{base}{pointers.format_path(path)}"
            if not references.accepts_value(kind, value):
                walk.add(
                    where,
                    "invalid_reference",
                    _("Not a valid %(kind)s reference.") % {"kind": kind},
                )
                continue
            walk.refs.append((kind, str(value), where))
    for pattern in definition.link_refs:
        for path, value in pointers.walk(settings_, pointers.parse(pattern)):
            # ``href`` and ``route`` point at nothing of ours (the
            # catalogue's schema holds them to https or a fixed route).
            if not isinstance(value, dict) or "ref" not in value:
                continue
            where = f"{base}{pointers.format_path(path)}"
            target = value["ref"]
            kind = target.get("kind") if isinstance(target, dict) else None
            ident = target.get("id") if isinstance(target, dict) else None
            if not (
                isinstance(kind, str) and references.accepts_value(kind, ident)
            ):
                walk.add(
                    where,
                    "invalid_reference",
                    _("Not a valid reference."),
                )
                continue
            walk.refs.append((kind, str(ident), where))


def collect_data(
    walk: Walk,
    definition: Spec,
    settings_: Any,
    base: str,
) -> None:
    """Hold every typed data prop to its declaration; what a valid one names
    and depends on joins the document's references."""
    limits = walk.catalogue.data_limits
    if limits is None:  # no declaration: ``parse_catalogue`` needs them
        return
    for pattern, declaration in definition.data.items():
        for path, value in pointers.walk(settings_, pointers.parse(pattern)):
            if value is None:
                continue
            where = f"{base}{pointers.format_path(path)}"
            outcome = data_sources.check(declaration, value, limits)
            for problem in outcome.problems:
                walk.add(
                    f"{where}{problem.path}",
                    problem.code,
                    data_sources.message(problem.code),
                )
            walk.refs.extend((k, t, where) for k, t in sorted(outcome.refs))
            walk.refs.extend((k, t, where) for k, t in sorted(outcome.deps))
            if declaration["field"] == "query":
                walk.queries += 1


def _check_node(
    walk: Walk,
    *,
    node_id: str,
    node: Any,
    path: pointers.Path,
    depth: int,
    parent: BlockDefinition | None,
    parent_id: str | None,
    levels_allowed: int,
) -> None:
    where = pointers.format_path(path)
    if not NODE_ID.match(node_id):
        walk.add(where, "invalid_node_id", _("Not a valid id."))
    elif node_id in walk.seen_ids:
        walk.add(where, "duplicate_node_id", _("This id is used twice."))
    walk.seen_ids.add(node_id)

    if not isinstance(node, dict):
        walk.add(where, "invalid_document", _("Must be an object."))
        return
    for extra in sorted(set(node) - NODE_KEYS):
        walk.add(f"{where}/{extra}", "invalid_document", _("Unknown property."))
    if "disabled" in node and not isinstance(node["disabled"], bool):
        walk.add(
            f"{where}/disabled", "invalid_document", _("Must be true or false.")
        )
    settings_ = node.get("settings")
    if not isinstance(settings_, dict):
        walk.add(
            f"{where}/settings", "invalid_document", _("Must be an object.")
        )
        settings_ = None

    definition = _definition_of(walk, node, where)
    if definition is None:
        return
    walk.block_types.add(definition.versioned_type)
    walk.per_type[definition.type].append(where)

    _check_placement(
        walk,
        node_id=node_id,
        definition=definition,
        where=where,
        depth=depth,
        parent=parent,
        parent_id=parent_id,
    )

    settings_where = f"{where}/settings"
    if settings_ is not None:
        _check_schema(walk, definition, settings_, settings_where)
        collect_references(walk, definition, settings_, settings_where)
        collect_data(walk, definition, settings_, settings_where)
        walk.node_targets += windows.targets_of(
            definition.node_refs, settings_, path
        )
        _sanitise_rich_text(walk, definition, settings_, settings_where)
        walk.nodes[node_id] = (definition, (*path, "settings"))

    _check_children(
        walk,
        node=node,
        node_id=node_id,
        definition=definition,
        path=path,
        depth=depth,
        levels_allowed=levels_allowed,
    )


def _definition_of(
    walk: Walk, node: dict[str, Any], where: str
) -> BlockDefinition | None:
    versioned = node.get("type")
    match = (
        VERSIONED_TYPE.match(versioned) if isinstance(versioned, str) else None
    )
    if match is None:
        walk.add(
            f"{where}/type",
            "invalid_block_type",
            _("The type must look like name@version."),
        )
        return None
    name, version = match.group(1), int(match.group(2))
    definition = walk.catalogue.get(name)
    if definition is None:
        walk.add(
            f"{where}/type",
            "unknown_block_type",
            _("This store has no block called %(type)s.") % {"type": name},
        )
        return None
    if version != definition.version:
        outdated = version < definition.version
        walk.add(
            f"{where}/type",
            "block_version_outdated" if outdated else "unknown_block_version",
            _("%(type)s is at version %(current)s; this is version %(sent)s.")
            % {
                "type": name,
                "current": definition.version,
                "sent": version,
            },
        )
        return None
    return definition


def _check_placement(
    walk: Walk,
    *,
    node_id: str,
    definition: BlockDefinition,
    where: str,
    depth: int,
    parent: BlockDefinition | None,
    parent_id: str | None,
) -> None:
    kind = KIND_SECTION if depth == 1 else KIND_BLOCK
    if kind not in definition.kinds:
        walk.add(
            f"{where}/type",
            "not_a_section" if depth == 1 else "not_a_block",
            _("%(type)s cannot be used here.") % {"type": definition.type},
        )
    elif depth == 1 and not (
        _placement_allowed(definition, walk.kind, walk.key)
        or walk.catalogue.group_takes(walk.key, definition.type)
    ):
        walk.add(
            f"{where}/type",
            "block_not_allowed_here",
            _("%(type)s cannot be used in this document.")
            % {"type": definition.type},
        )
    elif depth == 1 and not walk.catalogue.accepts_section(
        walk.key, definition.type
    ):
        params = {
            "type": definition.type,
            "template": page_type_of(walk.key) or "",
        }
        walk.add(
            f"{where}/type",
            "section_not_accepted",
            _("This page does not take a %(type)s section.") % params,
            params,
        )
    if parent is not None:
        slot = (
            _static_slot(parent, parent_id, node_id)
            if parent_id is not None
            else None
        )
        if slot is None and definition.type not in parent.children_allowed:
            walk.add(
                f"{where}/type",
                "child_not_allowed",
                _("%(type)s cannot go inside %(parent)s.")
                % {"type": definition.type, "parent": parent.type},
            )
        elif (
            slot is not None and definition.type != parent.static_children[slot]
        ):
            walk.add(
                f"{where}/type",
                "static_child_type",
                _("The %(slot)s part of %(parent)s must be a %(type)s.")
                % {
                    "slot": slot,
                    "parent": parent.type,
                    "type": parent.static_children[slot],
                },
            )
    if (
        definition.feature is not None
        and walk.kept.nodes.get(node_id) != definition.type
    ):
        enabled = _feature_enabled(walk, definition.feature)
        if enabled is None:
            walk.add(
                f"{where}/type",
                "unknown_feature",
                _("%(type)s needs a feature this platform does not have.")
                % {"type": definition.type},
            )
        elif not enabled:
            walk.add(
                f"{where}/type",
                "feature_disabled",
                _("%(type)s needs a feature that is off for this store.")
                % {"type": definition.type},
            )


def _static_slot(
    parent: BlockDefinition, parent_id: str, node_id: str
) -> str | None:
    """The slot of *parent* whose static child *node_id* is, if any."""
    return next(
        (
            slot
            for slot in parent.static_children
            if static_child_id(parent_id, slot) == node_id
        ),
        None,
    )


def _check_children(
    walk: Walk,
    *,
    node: dict[str, Any],
    node_id: str,
    definition: BlockDefinition,
    path: pointers.Path,
    depth: int,
    levels_allowed: int,
) -> None:
    where = pointers.format_path(path)
    has_blocks, has_order = "blocks" in node, "blockOrder" in node
    if has_blocks != has_order:
        walk.add(
            where,
            "invalid_document",
            _("blocks and blockOrder go together."),
        )
        return
    blocks = node["blocks"] if has_blocks else {}
    if not isinstance(blocks, dict):
        walk.add(f"{where}/blocks", "invalid_document", _("Must be an object."))
        return
    # A fixed part is hidden with ``disabled``; a document without it is
    # one the section cannot draw as designed.
    for slot in definition.static_children:
        if static_child_id(node_id, slot) not in blocks:
            walk.add(
                f"{where}/blocks",
                "static_child_missing",
                _(
                    "The %(slot)s part of %(type)s is missing: a part can be "
                    "hidden, not removed."
                )
                % {"slot": slot, "type": definition.type},
            )
    if not has_blocks:
        return
    order = node["blockOrder"]
    if not _is_permutation(order, blocks):
        walk.add(
            f"{where}/blockOrder",
            "order_mismatch",
            _("blockOrder must list every block exactly once."),
        )
    if not blocks:
        return
    if levels_allowed <= 0:
        walk.add(
            f"{where}/blocks",
            "max_depth_exceeded",
            _("Blocks cannot be nested this deep."),
        )
        return
    limit = min(
        definition.max_blocks or settings.BUILDER_MAX_BLOCKS_PER_NODE,
        settings.BUILDER_MAX_BLOCKS_PER_NODE,
    )
    if len(blocks) > limit:
        walk.add(
            f"{where}/blocks",
            "too_many_blocks",
            _("At most %(limit)s blocks fit here.") % {"limit": limit},
        )
    below = definition.children_max_depth
    for child_id, child in blocks.items():
        _check_node(
            walk,
            node_id=child_id,
            node=child,
            path=(*path, "blocks", child_id),
            depth=depth + 1,
            parent=definition,
            parent_id=node_id,
            levels_allowed=min(
                levels_allowed - 1, below - 1 if below else levels_allowed
            ),
        )


def _check_shape(data: Any, walk: Walk) -> bool:
    if not isinstance(data, dict):
        walk.add("", "invalid_document", _("Must be an object."))
        return False
    for extra in sorted(set(data) - DOCUMENT_KEYS):
        walk.add(f"/{extra}", "invalid_document", _("Unknown property."))
    sections, order = data.get("sections"), data.get("order")
    if not isinstance(sections, dict):
        walk.add("/sections", "invalid_document", _("Must be an object."))
        return False
    if not _is_permutation(order, sections):
        walk.add(
            "/order",
            "order_mismatch",
            _("order must list every section exactly once."),
        )
    if len(sections) > settings.BUILDER_MAX_SECTIONS_PER_DOCUMENT:
        walk.add(
            "/sections",
            "too_many_sections",
            _("At most %(limit)s sections fit in a document.")
            % {"limit": settings.BUILDER_MAX_SECTIONS_PER_DOCUMENT},
        )
    return True


def _check_root(walk: Walk, data: dict[str, Any]) -> None:
    """The document's own settings (a page's SEO fields), against what the
    catalogue declares for this kind of document. They are optional; a
    kind the catalogue gives no root settings takes none.

    A kind that has them can be translated before its default language
    says anything: the editor drops an empty ``settings``, and a store may
    write the English title first. Its overlay is then checked against no
    settings (``_check_node_overlay``) rather than refused as a node the
    document does not have."""
    root = walk.catalogue.roots.get(walk.kind.value)
    if "settings" not in data:
        if root is not None:
            walk.nodes[DOCUMENT_NODE] = (root, ("settings",))
        return
    if root is None:
        walk.add(
            "/settings",
            "document_settings_not_allowed",
            _("This kind of document has no settings of its own."),
        )
        return
    settings_ = data["settings"]
    if not isinstance(settings_, dict):
        walk.add("/settings", "invalid_document", _("Must be an object."))
        return
    _check_schema(walk, root, settings_, "/settings")
    collect_references(walk, root, settings_, "/settings")
    collect_data(walk, root, settings_, "/settings")
    _sanitise_rich_text(walk, root, settings_, "/settings")
    walk.nodes[DOCUMENT_NODE] = (root, ("settings",))


def _check_per_type_limits(walk: Walk) -> None:
    anchor = walk.catalogue.anchor_of(walk.key)
    for type_name, wheres in walk.per_type.items():
        if anchor is not None and type_name == anchor.type:
            continue  # ``anchor_issues`` says it, as ``anchor_repeated``
        definition = walk.catalogue.get(type_name)
        limit = definition.max_per_template if definition else None
        if limit is not None and len(wheres) > limit:
            for where in wheres[limit:]:
                walk.add(
                    where,
                    "block_limit_exceeded",
                    _("%(type)s can be used %(limit)s time(s) in a document.")
                    % {"type": type_name, "limit": limit},
                )


def _check_overlay(walk: Walk, data: dict[str, Any], i18n: Any) -> Any:
    """Validate and sanitise the per-language overlay; returns the overlay
    to store."""
    if not isinstance(i18n, dict):
        walk.add("/i18n", "invalid_i18n", _("Must be an object."))
        return {}
    cleaned = copy.deepcopy(i18n)
    locales = set(available_language_codes())
    default = settings.PARLER_DEFAULT_LANGUAGE_CODE
    for locale, per_node in cleaned.items():
        base = f"/i18n/{locale}"
        if locale not in locales or locale == default:
            walk.add(
                base,
                "unknown_locale",
                _("%(locale)s is not a language that can be translated.")
                % {"locale": locale},
            )
            continue
        if not isinstance(per_node, dict):
            walk.add(base, "invalid_i18n", _("Must be an object."))
            continue
        for node_id, overlay in per_node.items():
            _check_node_overlay(
                walk, data, locale, node_id, overlay, f"{base}/{node_id}"
            )
    return cleaned


def _check_node_overlay(
    walk: Walk,
    data: dict[str, Any],
    locale: str,
    node_id: str,
    overlay: Any,
    where: str,
) -> None:
    known = walk.nodes.get(node_id)
    if known is None:
        walk.add(where, "unknown_node", _("This document has no such block."))
        return
    if not isinstance(overlay, dict):
        walk.add(where, "invalid_i18n", _("Must be an object."))
        return
    definition, settings_path = known
    # The document's root settings are optional (``_check_root``); a
    # block's always exist.
    base_settings = (
        data.get("settings", {})
        if node_id == DOCUMENT_NODE
        else pointers.get(data, settings_path)
    )
    patterns = [pointers.parse(p) for p in definition.translatable]
    rich = [pointers.parse(p) for p in definition.rich_text]
    merged = copy.deepcopy(base_settings)
    applied: list[tuple[pointers.Path, str]] = []
    for pointer, value in overlay.items():
        field_where = f"{where}{pointer}" if pointer.startswith("/") else where
        try:
            segments = pointers.parse(pointer)
        except ValueError:
            walk.add(where, "invalid_i18n", _("Not a JSON pointer."))
            continue
        if not any(pointers.matches(p, segments) for p in patterns):
            walk.add(
                field_where,
                "untranslatable_setting",
                _("This setting is the same in every language."),
            )
            continue
        concrete = pointers.resolve_concrete(merged, segments)
        if concrete is None:
            walk.add(
                field_where,
                "unknown_setting",
                _("The default language has no such setting."),
            )
            continue
        if any(pointers.matches(p, segments) for p in rich):
            value = _clean_rich_value(walk, value, field_where)
        pointers.set_at(merged, concrete, value)
        overlay[pointer] = value
        applied.append((concrete, field_where))
    # A root translated before the draft has settings stands on its own in
    # that language (``published.resolve_document``), so it answers to the
    # whole schema, as an empty ``settings`` in the draft would.
    whole = node_id == DOCUMENT_NODE and "settings" not in data
    for error_path, issue in _schema_problems(walk, definition, merged):
        for concrete, field_where in applied:
            if error_path[: len(concrete)] == concrete:
                walk.issues.append(replace(issue, path=field_where))
                break
        else:
            if whole:
                walk.issues.append(replace(issue, path=where))


def _clean_rich_value(walk: Walk, value: Any, where: str) -> Any:
    if not isinstance(value, str):
        return value
    try:
        validate_rich_text(value)
    except DjangoValidationError as exc:
        for error in exc.error_list:
            walk.add(where, "unsupported_markup", error.messages[0])
        return value
    return record_natural_sizes(sanitize_html(value))


def validate_document(
    *,
    key: str,
    data: Any,
    i18n: Any,
    catalogue: Catalogue,
    feature_on: Callable[[str], bool],
    kept: Kept,
) -> tuple[list[Issue], Validated | None]:
    """Everything wrong with a document, or the document to store.

    References are collected here and checked by
    :func:`check_references` (at publish), so saving a draft whose product
    was deleted meanwhile is still possible. *kept* is what the stored
    document holds already (``stored.kept_of``): a kept node is never refused
    for a disabled or unknown store feature, nor a kept name for an icon that
    does not exist, while introducing one is.
    """
    kind = kind_of_key(key)
    walk = Walk(
        catalogue=catalogue,
        kind=kind or DocumentKind.PAGE,
        key=key,
        feature_on=feature_on,
        kept=kept,
    )
    if kind is None:
        walk.add("", "invalid_key", _("Not a valid document key."))
        return walk.issues, None

    if kind is DocumentKind.TEMPLATE and (
        key.partition(":")[2] not in catalogue.templates
    ):
        walk.add(
            "",
            "unknown_template",
            _("The storefront has no page type called %(name)s.")
            % {"name": key.partition(":")[2]},
        )
        return walk.issues, None

    if kind is DocumentKind.GROUP and (
        key.partition(":")[2] not in catalogue.groups
    ):
        walk.add(
            "",
            "unknown_group",
            _("The storefront has no section group called %(name)s.")
            % {"name": key.partition(":")[2]},
        )
        return walk.issues, None

    size = len(encode(data, i18n))
    if size > settings.BUILDER_MAX_DOCUMENT_BYTES:
        walk.add(
            "",
            "document_too_large",
            _("The document is larger than %(limit)s KB.")
            % {"limit": settings.BUILDER_MAX_DOCUMENT_BYTES // 1024},
        )
        return walk.issues, None

    cleaned = copy.deepcopy(data)
    if not _check_shape(cleaned, walk):
        return walk.issues, None
    _check_root(walk, cleaned)

    for section_id, section in cleaned["sections"].items():
        definition_levels = settings.BUILDER_MAX_DEPTH - 1
        _check_node(
            walk,
            node_id=section_id,
            node=section,
            path=("sections", section_id),
            depth=1,
            parent=None,
            parent_id=None,
            levels_allowed=_section_levels(walk, section, definition_levels),
        )
    walk.issues += anchor_issues(key, cleaned, catalogue)
    _check_per_type_limits(walk)
    limits = walk.catalogue.data_limits
    if limits is not None and walk.queries > limits.max_queries_per_document:
        walk.add(
            "", "too_many_queries", data_sources.message("too_many_queries")
        )
    walk.refs += [
        (references.WINDOW, each.target, pointers.format_path(each.path))
        for each in windows.lost(walk.node_targets, _types_by_id(walk))
    ]
    overlay = _check_overlay(walk, cleaned, i18n)

    if walk.issues:
        return walk.issues, None
    payload = encode(cleaned, overlay)
    return [], Validated(
        data=cleaned,
        i18n=overlay,
        block_types=sorted(walk.block_types),
        refs=references.merge(walk.refs),
        content_hash=hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
    )


def _types_by_id(walk: Walk) -> dict[str, str]:
    return {
        node_id: spec.type
        for node_id, (spec, _path) in walk.nodes.items()
        if isinstance(spec, BlockDefinition)
    }


def _section_levels(walk: Walk, section: Any, cap: int) -> int:
    """How many levels of blocks a section may hold: the store's cap,
    tightened by the section type's own ``children.maxDepth``."""
    if not isinstance(section, dict):
        return cap
    versioned = section.get("type")
    match = (
        VERSIONED_TYPE.match(versioned) if isinstance(versioned, str) else None
    )
    definition = walk.catalogue.get(match.group(1)) if match else None
    if definition is None or not definition.children_max_depth:
        return cap
    return min(cap, definition.children_max_depth)


def check_before_release(
    key: str, validated: Validated, catalogue: Catalogue
) -> list[Issue]:
    """What stops a RELEASE of a document that is valid to save: a reference
    to something that does not exist, a form nobody could answer
    (``builder.forms``), and a theme whose colours miss a contrast the
    catalogue requires (``severity: error`` rules only; a warning is the
    editor's)."""
    issues = check_references(validated.refs, catalogue)
    issues += form_issues(validated.data)
    kind = kind_of_key(key)
    root = catalogue.roots.get(kind.value) if kind else None
    if root is not None and root.contrast:
        settings_ = validated.data.get("settings") or {}
        try:
            outcomes = contrast.evaluate(root.contrast, settings_)
        except contrast.ContrastCatalogueError as exc:
            raise InvalidCatalogueError() from exc
        issues += [
            Issue(
                path=outcome.rule.path,
                code="insufficient_contrast",
                message=message_for(
                    "insufficient_contrast",
                    params := {
                        "rule": outcome.rule.id,
                        "ratio": contrast.format_ratio(outcome.ratio),
                        "min": f"{outcome.rule.min:g}",
                        **{
                            per_language("label", code): text
                            for code, text in outcome.rule.label.items()
                        },
                    },
                    "",
                ),
                params=params,
            )
            for outcome in outcomes
            if outcome.rule.severity == "error" and not outcome.passed
        ]
    return issues


def check_references(
    refs: references.Refs, catalogue: Catalogue | None
) -> list[Issue]:
    """One issue per reference to something that does not exist here. The
    pointers a document recorded are already absolute within it."""
    gone = references.missing(refs, catalogue)
    return [
        Issue(
            path=pointer,
            code="reference_not_found",
            message=message_for(
                "reference_not_found", {"kind": kind, "target": target}, ""
            ),
            params={"kind": kind, "target": target},
        )
        for kind, targets in gone.items()
        for target in sorted(targets)
        for pointer in refs[kind][target]
    ]
