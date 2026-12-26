"""The boundary to the storefront: the catalogue of blocks a store renders.

The storefront declares every section and block once (a Zod schema, its
version, which settings are translatable or references, its limits) and
serves the result per store:

``GET /api/builder/catalogue?schema=<schema>`` answers
``{hash, blocks: [...], icons: [...], ...}`` with ``ETag: "<hash>"``. The
body is immutable per build, so a process keeps its copy and revalidates
with ``If-None-Match`` (a 304 carries no body). Django validates every
save against that copy and adds only what it alone can check
(``builder.validation``).

Nothing is saved on a guess: when the storefront does not answer (a fetch or
a revalidation), :class:`StorefrontUnavailable` is raised and the caller
refuses, a copy held or not. The rule of ``texts.storefront``.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import requests
from django.conf import settings
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.protocols import Validator

from builder import contrast as contrast_module
from builder import data_sources, pointers, windows
from builder.icons import format_checker
from builder.models import DocumentKind, ReferenceKind
from builder.short_form import full_blocks, full_schema
from core.storefront import StorefrontUnavailable, base_url

logger = logging.getLogger(__name__)

#: The storefront's catalogue as each design is served it (pinned):
#: ``<design>.json`` for schemas the storefront names a design for, and
#: ``default.json`` for every other store.
PINNED_CATALOGUES = Path(__file__).parent / "catalogues"


@cache
def _load_pinned_catalogue(path: Path) -> Catalogue:
    return parse_catalogue(json.loads(path.read_text(encoding="utf-8")))


def pinned_catalogue(schema: str) -> Catalogue:
    """The pinned catalogue for store *schema* (``<schema>.json`` when it
    exists, else ``default.json``). Cached per file; never calls the
    storefront."""
    candidate = PINNED_CATALOGUES / f"{schema}.json"
    path = (
        candidate if candidate.is_file() else PINNED_CATALOGUES / "default.json"
    )
    return _load_pinned_catalogue(path)


#: Where a section or a block may be placed.
KIND_SECTION = "section"
KIND_BLOCK = "block"

REFERENCE_KINDS = frozenset(ReferenceKind.values)

#: A static child's slot: camelCase and short enough that its id,
#: :func:`static_child_id`, keeps a UUID parent, or the hash a longer parent
#: id gives, within a node id's 64 characters (``validation.NODE_ID``).
STATIC_SLOT = re.compile(r"^[a-z][A-Za-z0-9]{0,26}$")


#: The longest a node id may be (``validation.NODE_ID``).
NODE_ID_MAX_LENGTH = 64

_FNV64_OFFSET = 0xCBF29CE484222325
_FNV64_PRIME = 0x100000001B3


def _fnv1a64(text: str) -> str:
    """FNV-1a, 64 bits, over the id's characters (an id is ASCII), as 16 hex
    digits: the storefront's ``fnv1a64`` in ``shared/builder/staticParts.ts``."""
    value = _FNV64_OFFSET
    for char in text:
        value = ((value ^ ord(char)) * _FNV64_PRIME) & 0xFFFFFFFFFFFFFFFF
    return f"{value:016x}"


def static_child_id(parent_id: str, slot: str) -> str:
    """The id of *parent_id*'s static child in *slot*. Derived, never chosen:
    an upgrade that makes the child, the editor and this validation all reach
    the same id, so its translations stay keyed to it.

    ``<parentId>-<slot>`` while that fits a node id; a parent id too long for
    it (any id up to 64 characters is valid) gives a 64-bit hash of itself in
    its place, ``<16 hex digits>_<slot>``, which always fits. The two forms
    never meet: a plain id holds a ``-`` and a hashed one none (neither the
    hex digits nor a slot, ``STATIC_SLOT``, holds one), so a parent whose id
    is a hash's 16 digits cannot name another parent's part. The storefront's
    ``staticChildId``, held to the same vector."""
    plain = f"{parent_id}-{slot}"
    if len(plain) <= NODE_ID_MAX_LENGTH:
        return plain
    return f"{_fnv1a64(parent_id)}_{slot}"


@dataclass(frozen=True, slots=True)
class BlockDefinition:
    """One block or section type of the storefront's build."""

    type: str
    version: int
    accepts: frozenset[int]
    schema: dict[str, Any]
    translatable: tuple[str, ...]
    rich_text: tuple[str, ...]
    refs: dict[str, str]
    #: ``data``: pointer -> declaration of a setting that is a typed data
    #: prop (``builder.data_sources``).
    data: dict[str, dict[str, Any]]
    #: Pointer patterns (``linkRefs``) of the settings that are links: ``{href}``,
    #: ``{route}`` or ``{ref: {kind, id}}``. Only the last one points at
    #: something of ours, and its kind is in the data, not here.
    link_refs: tuple[str, ...]
    #: The settings that name another node of the same document, by pointer
    #: pattern, with the block types that node may be (``builder.windows``).
    node_refs: dict[str, frozenset[str]]
    max_blocks: int | None
    max_per_template: int | None
    children_allowed: frozenset[str]
    children_max_depth: int | None
    #: ``static``: slot -> the block type of the fixed child in it (a
    #: section's buttons). Every slot is filled, under
    #: :func:`static_child_id`; the merchant may hide one, never remove it.
    static_children: dict[str, str]
    kinds: frozenset[str]
    groups: frozenset[str] | None
    templates: frozenset[str] | None
    #: ``anchorOf``: the page types whose ANCHOR it is, the section that is
    #: the page's working part (:attr:`Catalogue.anchors`). A section group's
    #: is named by ``groupAnchors`` instead.
    anchor_of: frozenset[str]
    feature: str | None
    deprecated: bool
    #: ``upgrade``: an older version -> the steps from it to the one after it,
    #: as the storefront wrote them. Read by ``builder.upgrade_steps`` when a
    #: stored node is brought on, never here: a kind of step this release does
    #: not know must not refuse every save.
    upgrade: dict[int, tuple[dict[str, Any], ...]]
    #: ``presets``: id -> how many children that preset makes with the node.
    preset_children: dict[str, int]
    validator: Validator = field(compare=False, repr=False)

    @property
    def versioned_type(self) -> str:
        return f"{self.type}@{self.version}"


@dataclass(frozen=True, slots=True)
class RootDefinition:
    """The settings a kind of document carries at its root (a page's SEO
    fields), declared by the catalogue's ``documentKinds``. It answers the
    same questions as a :class:`BlockDefinition` for its ``settings``."""

    schema: dict[str, Any]
    translatable: tuple[str, ...]
    rich_text: tuple[str, ...]
    refs: dict[str, str]
    data: dict[str, dict[str, Any]]
    link_refs: tuple[str, ...]
    #: The pairs of colours a theme must keep a contrast between
    #: (``builder.contrast``); empty for every other kind of document.
    contrast: tuple[contrast_module.Rule, ...]
    #: ``defaults``: the settings a NEW store of this view's design starts
    #: with (the theme's), or ``None`` when the catalogue states none.
    defaults: dict[str, Any] | None
    validator: Validator = field(compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class CatalogueIcon:
    """One icon stores use most (the catalogue's ``icons``): its name as
    a store saves it (``i-lucide-zap``) and the editor's label for it in
    every language of the storefront, by language code."""

    name: str
    labels: dict[str, str]


#: What a settings object is validated against: a block's or a document root's.
Spec = BlockDefinition | RootDefinition


@dataclass(frozen=True, slots=True)
class Catalogue:
    hash: str
    blocks: tuple[BlockDefinition, ...]
    roots: dict[str, RootDefinition] = field(default_factory=dict)
    #: The page types that are fixed templates (home, about, ...); any
    #: other page is a custom ``page:<key>``. The storefront's routing.
    templates: frozenset[str] = frozenset()
    #: Those of ``templates`` no route renders by itself
    #: (``templatesWithoutAddress``, the storefront's ``staticLayoutPath``): a
    #: link can name none of them (``builder.references``).
    templates_without_address: frozenset[str] = frozenset()
    #: The section groups declared by blocks of this design (e.g. header,
    #: footer, mobile), excluding ``theme`` whose document key is ``theme``.
    groups: frozenset[str] = frozenset()
    #: The first path segments no custom page can take (``reservedSegments``):
    #: the storefront's routes, locales, the gateway's paths and every page
    #: type a static route renders. Read by :meth:`takes_page`.
    reserved_segments: frozenset[str] = frozenset()
    #: The shape of a custom page's slug (``pageSlugPattern``, the storefront's
    #: ``CUSTOM_PAGE_SLUG_PATTERN``). A document key's slug is wider
    #: (``builder.models``: it takes ``_``). Matched whole.
    page_slug: re.Pattern[str] = re.compile("")
    #: The caps for typed data props (``dataLimits``); the catalogue states
    #: them whenever a block declares ``data``.
    data_limits: data_sources.DataLimits | None = None
    #: The icons stores use most (``icons``), read outside a block's own
    #: icon setting by two readers: a blog category's icon (``blog.icons``) and
    #: the upgrade step that put an icon setting onto the list
    #: (``builder.upgrade_steps``).
    icons: tuple[CatalogueIcon, ...] = ()
    #: The anchor of each page type and section group that has one, by place
    #: (:func:`place_of`): a page's from its block's ``anchorOf``, a group's
    #: from ``groupAnchors`` (``group:footer``: the store's footer). It is the
    #: section that is the working part, which the document holds exactly
    #: once, at the top level and shown. Read by :meth:`anchor_of`.
    anchors: dict[str, BlockDefinition] = field(default_factory=dict)
    #: The document of each place with an anchor, as a store that saved none
    #: has it (``templateDefaults``, ``groupDefaults``), by place.
    template_defaults: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The page types a missing anchor is added to first, before the sections
    #: the page has (``templatesAnchorFirst``: a product, a post); on the others
    #: it goes last. ``None`` is a storefront from before the list, whose pages
    #: gain no anchor (``anchors.AnchorPlaceUnknown``).
    templates_anchor_first: frozenset[str] | None = None
    #: The sections a page type takes besides its anchor
    #: (``templateAccepts``); one that is not listed takes every section its
    #: blocks' own ``templates`` let in. Read by :meth:`accepts_section`.
    template_accepts: dict[str, frozenset[str]] = field(default_factory=dict)
    #: The sections a group takes besides those whose own ``groups`` name it
    #: (``groupAccepts``), which stay a page's too. Read by
    #: :meth:`group_takes`.
    group_accepts: dict[str, frozenset[str]] = field(default_factory=dict)
    #: The body the storefront answered, as it answered it (its short form
    #: too, ``builder.short_form``): what an AI app is shown to write blocks
    #: with (``builder.services.review.offered_catalogue``).
    payload: dict[str, Any] = field(
        default_factory=dict, compare=False, repr=False
    )
    _index: dict[str, BlockDefinition] = field(
        default_factory=dict, compare=False, repr=False
    )

    def get(self, type_name: str) -> BlockDefinition | None:
        return self._index.get(type_name)

    def anchor_of(self, key: str) -> BlockDefinition | None:
        """The anchor of the page or section group document *key* is drawn
        on, if it has one. ``page:contact`` is drawn on the contact page as
        ``template:contact`` is, and before it
        (``published._page_document_key``), so both hold the anchor."""
        return self.anchors.get(place_of(key))

    def group_takes(self, key: str, type_name: str) -> bool:
        """Whether the section group of document *key* takes a section whose
        block does not name the group itself."""
        kind, _, name = key.partition(":")
        return (
            kind == DocumentKind.GROUP.value
            and type_name in self.group_accepts.get(name, ())
        )

    def accepts_section(self, key: str, type_name: str) -> bool:
        """Whether the page of document *key* takes a section of this type:
        its anchor, and what ``templateAccepts`` lists for it."""
        anchor = self.anchor_of(key)
        accepted = self.template_accepts.get(page_type_of(key) or "")
        return (
            accepted is None
            or type_name in accepted
            or (anchor is not None and anchor.type == type_name)
        )

    def icon(self, name: str) -> CatalogueIcon | None:
        return next((icon for icon in self.icons if icon.name == name), None)

    def takes_page(self, slug: str) -> bool:
        """Whether a store may make ``page:<slug>``: a plain custom page
        address (``page_slug``) that no route, locale or service answers
        (``reserved_segments``) and that is no page type of this store's design
        (``templates``). A page under a page type's name would be read in place
        of the template (``published._page_document_key``), and the template's
        edits would not show. The storefront's ``isCustomPageSlug``;
        ``tests/fixtures/builder/page-address-cases.json`` holds both to the
        same answers."""
        return (
            self.has_page_slug_shape(slug)
            and slug not in self.reserved_segments
            and slug not in self.templates
        )

    def has_page_slug_shape(self, slug: str) -> bool:
        return self.page_slug.fullmatch(slug) is not None


def page_type_of(key: str) -> str | None:
    """The page a document is drawn on, by name: ``contact`` for
    ``template:contact`` and for ``page:contact``. ``None`` for a document
    that is no page (the theme, a section group)."""
    kind, _, name = key.partition(":")
    return name if kind in {DocumentKind.TEMPLATE, DocumentKind.PAGE} else None


def place_of(key: str) -> str:
    """Where the document *key* is drawn, as :attr:`Catalogue.anchors` names
    it: the page type (:func:`page_type_of`), or for a section group its own
    key, whose ``:`` no page type has."""
    return page_type_of(key) or key


def sections_of_type(
    data: dict[str, Any], type_name: str
) -> list[tuple[str, dict[str, Any]]]:
    """``(id, node)`` of the sections of block *type_name* at the top level
    of document *data*, of any version, in the order the page draws them."""
    sections, order = data["sections"], data.get("order")
    listed = order if isinstance(order, list) else []
    ids = [i for i in listed if isinstance(i, str) and i in sections]
    return [
        (node_id, node)
        for node_id in dict.fromkeys([*ids, *sections])
        if isinstance(node := sections[node_id], dict)
        and str(node.get("type")).partition("@")[0] == type_name
    ]


def _optional_set(raw: Any) -> frozenset[str] | None:
    return None if raw is None else frozenset(str(item) for item in raw)


def _rich_text_pointers(
    schema: Any, prefix: tuple[str, ...] = ()
) -> Iterator[str]:
    """Pointers (``*`` for a list's elements) of the settings whose schema
    says ``contentMediaType: text/html``: those are rich text, held to the
    sanitiser policy. *schema* is written out in full
    (``builder.short_form``)."""
    if not isinstance(schema, dict):
        return
    if schema.get("contentMediaType") == "text/html":
        yield "".join(
            "/" + part.replace("~", "~0").replace("/", "~1") for part in prefix
        )
    for name, sub in (schema.get("properties") or {}).items():
        yield from _rich_text_pointers(sub, (*prefix, name))
    yield from _rich_text_pointers(schema.get("items"), (*prefix, "*"))
    for combinator in ("anyOf", "oneOf", "allOf"):
        for sub in schema.get(combinator) or ():
            yield from _rich_text_pointers(sub, prefix)


def _parse_block(
    raw: dict[str, Any], formats: FormatChecker
) -> BlockDefinition:
    schema = raw["schema"]
    limits = raw.get("limits") or {}
    children = raw.get("children") or {}
    refs = _parse_refs(raw.get("refs"))
    translatable = tuple(str(p) for p in raw.get("translatable") or ())
    return BlockDefinition(
        type=str(raw["type"]),
        version=int(raw["version"]),
        accepts=frozenset(int(v) for v in raw.get("accepts") or ()),
        schema=schema,
        translatable=translatable,
        rich_text=tuple(dict.fromkeys(_rich_text_pointers(schema))),
        refs=refs,
        data=_parse_data(raw.get("data")),
        link_refs=_parse_link_refs(raw["linkRefs"], translatable),
        node_refs=windows.node_pointers(schema),
        max_blocks=limits.get("maxBlocks"),
        max_per_template=limits.get("maxPerTemplate"),
        children_allowed=frozenset(
            str(t) for t in children.get("allowed") or ()
        ),
        children_max_depth=children.get("maxDepth"),
        static_children=_parse_static(raw.get("static")),
        kinds=frozenset(raw["kinds"]),
        groups=_optional_set(raw.get("groups")),
        templates=_optional_set(raw.get("templates")),
        anchor_of=frozenset(str(name) for name in raw.get("anchorOf") or ()),
        feature=raw.get("feature"),
        deprecated=bool(raw.get("deprecated", False)),
        upgrade={
            int(version): tuple(steps)
            for version, steps in (raw.get("upgrade") or {}).items()
        },
        preset_children={
            str(preset["id"]): len(preset.get("blocks") or ())
            for preset in raw.get("presets") or ()
        },
        validator=Draft202012Validator(schema, format_checker=formats),
    )


def _parse_static(raw: Any) -> dict[str, str]:
    """A block's static children by slot. A slot no id can be derived from
    is a catalogue bug, refused when the catalogue is read."""
    static = {str(slot): str(kind) for slot, kind in (raw or {}).items()}
    if bad := sorted(slot for slot in static if not STATIC_SLOT.match(slot)):
        raise ValueError(f"static slots must be short camelCase names: {bad}")
    return static


def _overlaps(first: str, second: str) -> bool:
    """Whether two pointer patterns can name the same place or one lies
    under the other (``*`` matches any one segment)."""
    return all(
        a == b or pointers.WILDCARD in (a, b)
        for a, b in zip(pointers.parse(first), pointers.parse(second))
    )


def _parse_link_refs(
    raw: Any, translatable: tuple[str, ...]
) -> tuple[str, ...]:
    """The link pointers of a block or a root, a required key (``[]`` for
    none): a catalogue that left it out would index no link at all. A link
    resolves to the path of the viewer's language, so it is never
    translatable, and neither is anything in it or around it: a link pointer
    that equals, lies under or holds a translatable pointer is a catalogue
    bug, refused when the catalogue is read."""
    link_refs = tuple(str(p) for p in raw)
    if both := sorted(
        (link, text)
        for link in link_refs
        for text in translatable
        if _overlaps(link, text)
    ):
        raise ValueError(f"link settings cannot be translatable: {both}")
    return link_refs


def _parse_data(raw: Any) -> dict[str, dict[str, Any]]:
    """The ``data`` map of a block: ``{pointer: declaration}``. A declaration
    the catalogue got wrong is a catalogue bug, refused when it is read."""
    data = {str(k): dict(v) for k, v in (raw or {}).items()}
    for pointer, declaration in data.items():
        field_ = declaration.get("field")
        if field_ == "ref":
            known = declaration.get("kind") in REFERENCE_KINDS
        elif field_ == "query":
            known = declaration.get("source") in data_sources.QUERY_KIND and (
                isinstance(declaration.get("maxLimit"), int)
            )
        else:
            known = False
        if not known:
            raise ValueError(f"unknown data declaration at {pointer}")
    return data


def _parse_refs(raw: Any) -> dict[str, str]:
    refs = {str(k): str(v) for k, v in (raw or {}).items()}
    if not set(refs.values()) <= REFERENCE_KINDS:
        raise ValueError("unknown reference kind")
    return refs


def _parse_root(raw: dict[str, Any], formats: FormatChecker) -> RootDefinition:
    # A root names no shape, in either form: one that does is refused.
    schema = full_schema(raw["schema"], {})
    translatable = tuple(str(p) for p in raw.get("translatable") or ())
    return RootDefinition(
        schema=schema,
        translatable=translatable,
        rich_text=tuple(dict.fromkeys(_rich_text_pointers(schema))),
        refs=_parse_refs(raw.get("refs")),
        data=_parse_data(raw.get("data")),
        link_refs=_parse_link_refs(raw["linkRefs"], translatable),
        contrast=contrast_module.parse_rules(raw.get("contrast")),
        defaults=(
            dict(raw["defaults"]) if raw.get("defaults") is not None else None
        ),
        validator=Draft202012Validator(schema, format_checker=formats),
    )


def _parse_icon(raw: dict[str, Any]) -> CatalogueIcon:
    """One entry of ``icons``. A name that is not a non-empty string, or a
    language of ``settings.LANGUAGES`` without a non-empty label, is a
    catalogue bug, refused when it is read: the admin labels each choice in
    its own language."""
    name = raw["name"]
    labels = raw["labels"]
    if not (isinstance(name, str) and name and isinstance(labels, dict)):
        raise ValueError("unexpected icon")
    for code, _name in settings.LANGUAGES:
        label = labels.get(code)
        if not (isinstance(label, str) and label):
            raise ValueError(f"icon {name} has no {code} label")
    return CatalogueIcon(
        name=name, labels={str(k): str(v) for k, v in labels.items()}
    )


def parse_catalogue(payload: Any) -> Catalogue:
    try:
        # Absent from a storefront whose icon settings list their own names.
        formats = format_checker(payload.get("iconSets"))
        blocks = tuple(
            _parse_block(raw, formats) for raw in full_blocks(payload)
        )
        roots = {
            str(kind): _parse_root(raw, formats)
            for kind, raw in (payload.get("documentKinds") or {}).items()
        }
        declares_data = any(b.data for b in blocks) or any(
            r.data for r in roots.values()
        )
        raw_limits = payload.get("dataLimits")
        if declares_data and raw_limits is None:
            raise ValueError("data is declared without dataLimits")
        _check_static_types(blocks)
        by_type = {block.type: block for block in blocks}
        # Absent from a storefront that has no anchors.
        template_defaults = {
            str(name): dict(document)
            for name, document in (
                payload.get("templateDefaults") or {}
            ).items()
        }
        anchors = _parse_anchors(blocks, template_defaults)
        # Absent from a storefront whose groups have no working part.
        group_defaults = _by_group(payload.get("groupDefaults") or {})
        group_anchors = _parse_group_anchors(
            payload.get("groupAnchors") or {}, blocks, group_defaults
        )
        return Catalogue(
            hash=str(payload["hash"]),
            blocks=blocks,
            roots=roots,
            templates=frozenset(str(t) for t in payload.get("templates") or ()),
            templates_without_address=frozenset(
                str(t) for t in payload["templatesWithoutAddress"]
            ),
            groups=frozenset(
                group
                for block in blocks
                for group in (block.groups or ())
                if group != DocumentKind.THEME.value
            ),
            reserved_segments=frozenset(
                str(segment) for segment in payload["reservedSegments"]
            ),
            page_slug=re.compile(str(payload["pageSlugPattern"])),
            icons=tuple(_parse_icon(raw) for raw in payload["icons"]),
            anchors=anchors | group_anchors,
            template_defaults=template_defaults | group_defaults,
            templates_anchor_first=_parse_anchor_first(
                payload.get("templatesAnchorFirst"), anchors
            ),
            template_accepts=_parse_template_accepts(
                payload["templateAccepts"],
                payload.get("templates") or (),
                by_type.keys(),
            ),
            group_accepts=_parse_group_accepts(
                payload.get("groupAccepts") or {}, blocks
            ),
            data_limits=(
                data_sources.DataLimits.parse(raw_limits)
                if raw_limits is not None
                else None
            ),
            payload=dict(payload),
            _index=by_type,
        )
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        re.error,
    ) as exc:
        raise StorefrontUnavailable("unexpected catalogue shape") from exc


def _parse_anchors(
    blocks: tuple[BlockDefinition, ...], defaults: dict[str, dict[str, Any]]
) -> dict[str, BlockDefinition]:
    """The anchor of each page type that has one. A page has one anchor; it
    is a section and nothing else, placed on that page, that no store feature
    can switch off; and the page's default document holds it once, shown. No
    document could satisfy a catalogue that says otherwise, so it is refused
    when it is read."""
    anchors: dict[str, BlockDefinition] = {}
    for block in blocks:
        for name in sorted(block.anchor_of):
            if name in anchors:
                raise ValueError(f"{name} has two anchors")
            if (
                block.kinds != {KIND_SECTION}
                or name not in (block.templates or ())
                or block.feature is not None
            ):
                raise ValueError(f"{block.type} cannot be the anchor of {name}")
            _check_default(name, block, defaults)
            anchors[name] = block
    return anchors


def _check_default(
    place: str, block: BlockDefinition, defaults: dict[str, dict[str, Any]]
) -> None:
    held = sections_of_type(defaults[place], block.type)
    if len(held) != 1 or held[0][1].get("disabled"):
        raise ValueError(f"the default {place} must show its anchor")


def _by_group(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """What the catalogue says of each group, by the group's document key."""
    return {
        f"{DocumentKind.GROUP.value}:{name}": dict(document)
        for name, document in raw.items()
    }


def _parse_group_anchors(
    raw: dict[str, str],
    blocks: tuple[BlockDefinition, ...],
    defaults: dict[str, dict[str, Any]],
) -> dict[str, BlockDefinition]:
    """``groupAnchors``: the anchor of each section group that has one, by the
    group's document key, held to what a page's is (:func:`_parse_anchors`)."""
    by_type = {block.type: block for block in blocks}
    anchors: dict[str, BlockDefinition] = {}
    for name, type_name in raw.items():
        block = by_type[type_name]
        if (
            block.kinds != {KIND_SECTION}
            or name not in (block.groups or ())
            or block.feature is not None
        ):
            raise ValueError(f"{type_name} cannot be the anchor of {name}")
        key = f"{DocumentKind.GROUP.value}:{name}"
        _check_default(key, block, defaults)
        anchors[key] = block
    return anchors


def _parse_group_accepts(
    raw: dict[str, Any], blocks: tuple[BlockDefinition, ...]
) -> dict[str, frozenset[str]]:
    """``groupAccepts``. A group no block names is a misspelt one, whose real
    group would refuse the sections, so it is refused."""
    known = {group for block in blocks for group in (block.groups or ())}
    if unknown := sorted(raw.keys() - known):
        raise ValueError(f"groupAccepts lists unknown groups {unknown}")
    return {name: frozenset(types) for name, types in raw.items()}


def _parse_anchor_first(
    raw: Any, anchors: dict[str, BlockDefinition]
) -> frozenset[str] | None:
    """``templatesAnchorFirst``, or ``None`` without it. A list that names a
    page with no anchor contradicts the blocks, so it is refused."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise TypeError("templatesAnchorFirst must be a list")
    first = frozenset(str(name) for name in raw)
    if unknown := sorted(first - anchors.keys()):
        raise ValueError(f"no anchor to put first on {unknown}")
    return first


def _parse_template_accepts(
    raw: dict[str, Any],
    templates: Collection[str],
    block_types: Collection[str],
) -> dict[str, frozenset[str]]:
    """``templateAccepts``. A page or a block the catalogue does not have is a
    misspelt name, so it is refused."""
    if not isinstance(raw, dict):
        raise TypeError("templateAccepts must be a mapping")
    if unknown := sorted(raw.keys() - set(templates)):
        raise ValueError(f"templateAccepts lists unknown pages {unknown}")
    known = set(block_types)
    accepted: dict[str, frozenset[str]] = {}
    for name, types in raw.items():
        if not isinstance(types, list):
            raise TypeError(f"templateAccepts[{name!r}] must be a list")
        items = frozenset(str(t) for t in types)
        if missing := sorted(items - known):
            raise ValueError(
                f"templateAccepts[{name!r}] lists unknown blocks {missing}"
            )
        accepted[str(name)] = items
    return accepted


def _check_static_types(blocks: tuple[BlockDefinition, ...]) -> None:
    """Every static slot can be filled: it names a block of the catalogue
    that is placed inside another (``kinds`` holds ``block``) and has no
    parts of its own (a part of a part could nest without end, and its id
    would outgrow ``NODE_ID``), and the block's ``maxBlocks`` and the
    store's cap leave room for all its parts and for the children each of
    its presets makes with them (a node made from a preset holds both). A
    catalogue no document could satisfy is a catalogue bug, refused when it
    is read."""
    by_type = {block.type: block for block in blocks}
    if bad := sorted(
        f"{block.type}.{slot}"
        for block in blocks
        for slot, kind in block.static_children.items()
        if kind not in by_type
        or KIND_BLOCK not in by_type[kind].kinds
        or by_type[kind].static_children
    ):
        raise ValueError(f"static slots must name a block without parts: {bad}")
    cap = settings.BUILDER_MAX_BLOCKS_PER_NODE
    if crowded := sorted(
        block.type
        for block in blocks
        if len(block.static_children) > min(block.max_blocks or cap, cap)
    ):
        raise ValueError(f"more static parts than blocks fit: {crowded}")
    if crowded := sorted(
        f"{block.type}.{preset}"
        for block in blocks
        for preset, children in block.preset_children.items()
        if children + len(block.static_children)
        > min(block.max_blocks or cap, cap)
    ):
        raise ValueError(
            f"presets that make more children than blocks fit: {crowded}"
        )


@dataclass(slots=True)
class _Held:
    etag: str
    checked_at: float
    catalogue: Catalogue


_held: dict[str, _Held] = {}
_lock = threading.Lock()


def clear_catalogue_cache() -> None:
    with _lock:
        _held.clear()


def fetch_catalogue(schema: str) -> Catalogue:
    """The catalogue of what store *schema* renders.

    Held per process and revalidated by ETag once
    ``BUILDER_CATALOGUE_REVALIDATE_SECONDS`` have passed, so the hot paths
    cost a dict lookup and a deploy of the storefront is picked up within
    that window. Exactly the rule of ``texts``: when the storefront does not
    answer a revalidation, nothing is checked and the caller refuses, held
    copy or not.
    """
    now = time.monotonic()
    held = _held.get(schema)
    if (
        held is not None
        and now - held.checked_at
        < settings.BUILDER_CATALOGUE_REVALIDATE_SECONDS
    ):
        return held.catalogue

    headers = {"Accept": "application/json"}
    if held is not None:
        headers["If-None-Match"] = held.etag
    try:
        response = requests.get(
            f"{base_url()}/api/builder/catalogue",
            params={"schema": schema},
            headers=headers,
            timeout=settings.BUILDER_STOREFRONT_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning("Builder catalogue unavailable: %s", exc)
        raise StorefrontUnavailable(str(exc)) from exc

    if response.status_code == 304 and held is not None:
        held.checked_at = now
        return held.catalogue
    if response.status_code != 200:
        logger.warning("Builder catalogue answered %s", response.status_code)
        raise StorefrontUnavailable(
            f"catalogue answered {response.status_code}"
        )
    try:
        catalogue = parse_catalogue(response.json())
    except (ValueError, StorefrontUnavailable) as exc:
        # The storefront answered and Django cannot read what it said: a
        # contract broken between two releases (a storefront older than the
        # catalogue shape this release requires), never a passing outage.
        # Every save, publish and provisioning step refuses until it is
        # fixed, so it is an ERROR with what went wrong and where.
        logger.error(
            "Builder catalogue of %s for %s cannot be read: %r",
            base_url(),
            schema,
            exc.__cause__ or exc,
            exc_info=exc,
        )
        if isinstance(exc, StorefrontUnavailable):
            raise
        raise StorefrontUnavailable("catalogue is not JSON") from exc

    with _lock:
        _held[schema] = _Held(
            etag=response.headers.get("ETag") or f'"{catalogue.hash}"',
            checked_at=now,
            catalogue=catalogue,
        )
    return catalogue
