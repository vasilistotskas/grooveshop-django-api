"""Bring the stored documents up to the current version of their blocks.

The storefront upgrades an older node when it reads one, and the editor when
it loads one (``shared/builder/*Upgrades.ts``), but Django accepts only the
current version of a block, so a draft nobody opened since a block moved
cannot be published, and a release written before a block took data settings
records no dependency rows for them. This module is the same upgrades, for
writing into what is stored: ``manage.py persist_block_upgrades``. A
translation is kept apart from its node, by setting pointer, so it moves with
it: :func:`upgrade_translations`.

They are written twice on purpose. Django cannot run the storefront's
TypeScript, and the catalogue states a block's current version, not how to
reach it. ``tests/fixtures/builder/upgrade-cases.json`` is the storefront's
list of cases, a pinned copy its own spec proves against the real blocks;
``tests/unit/builder/test_block_upgrades.py`` holds this port to it, so a
change on one side that the other does not make fails one of the two suites.
"""

from __future__ import annotations

import copy
import itertools
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from builder import pointers
from builder.anchors import AnchorPlaceUnknown, with_anchor
from builder.document_rewrite import DocumentRefused
from builder.published import localised
from builder.storefront import BlockDefinition, Catalogue, static_child_id
from builder.validation import VERSIONED_TYPE

Settings = dict[str, Any]
Upgrade = Callable[[Settings], Settings]


@dataclass(frozen=True)
class SchemaUpgrade:
    """An upgrade that reads its block's CURRENT definition (its presets) and
    the catalogue (the icons it offers): what it may write is what the
    catalogue offers now, as the storefront's upgrade reads its own list and
    preset as they are now."""

    run: Callable[[Settings, BlockDefinition, Catalogue], Settings]


#: What the first product rails called their orderings, and what each sorted by.
LEGACY_PRODUCT_ORDERING = {
    "featured": "mostViewed",
    "newest": "newest",
    "popular": "mostLiked",
    "discounted": "discounted",
    "rating": "topRated",
}


@dataclass(frozen=True, slots=True)
class UpgradePart:
    """One static part a :class:`PartsUpgrade` makes: its block at the
    version current when the step was written, which of the node's settings
    each of its own settings takes (by pointer), and an optional pointer
    (``shown_by``) to a boolean setting of the node that controlled whether
    the part was shown."""

    type: str
    settings: dict[str, str]
    shown_by: str | None = None


@dataclass(frozen=True)
class PartsUpgrade:
    """An upgrade that gives a node its static parts (the catalogue's
    ``static``): each part, by slot, is made under its derived id
    (:func:`~builder.storefront.static_child_id`) from the node's settings it
    names, which leave the node; a setting the node does not hold is left out
    of the part. When a part names ``shown_by``, it is made with
    ``"disabled": True`` unless the node's setting at that pointer held
    ``True``, and that setting leaves the node like the moved ones. A
    language's translations follow them (:func:`upgrade_translations`). The
    storefront's ``upgradeIntoParts``.

    ``parts``: slot -> :class:`UpgradePart` (``type`` as ``<type>@<version>``,
    ``settings`` mapping each part setting to the node's setting by pointer:
    ``/ctaText``, or ``/prompt/ctaText`` inside an object setting, which keeps
    its other keys, and optional ``shown_by`` pointer).
    """

    parts: dict[str, UpgradePart]

    def run(self, node: dict[str, Any], node_id: str) -> dict[str, Any]:
        settings = node["settings"]
        sources = [
            pointers.parse(source)
            for part in self.parts.values()
            for source in (
                *part.settings.values(),
                *((part.shown_by,) if part.shown_by is not None else ()),
            )
        ]
        made = {
            static_child_id(node_id, slot): self._part_node(settings, part)
            for slot, part in self.parts.items()
        }
        kept = copy.deepcopy(settings)
        for *path, key in sources:
            holder = _held(kept, tuple(path))
            if holder and isinstance(holder[0], dict):
                holder[0].pop(key, None)
        return {
            **node,
            "settings": kept,
            "blocks": {**(node.get("blocks") or {}), **made},
            "blockOrder": [*(node.get("blockOrder") or []), *made],
        }

    @staticmethod
    def _part_node(settings: Settings, part: UpgradePart) -> dict[str, Any]:
        made: dict[str, Any] = {
            "type": part.type,
            "settings": {
                to: copy.deepcopy(value)
                for to, source in part.settings.items()
                for value in _held(settings, pointers.parse(source))
            },
        }
        if part.shown_by is not None:
            held = _held(settings, pointers.parse(part.shown_by))
            if not (held and held[0] is True):
                made["disabled"] = True
        return made


@dataclass(frozen=True, slots=True)
class NodeUpgrade:
    """An upgrade that reads and writes the whole node, its children included,
    and is given the node's id to derive theirs from."""

    run: Callable[[dict[str, Any], str], dict[str, Any]]


def _held(settings: Settings, path: tuple[str, ...]) -> list[Any]:
    """The value at ``path`` as a list of one, or an empty list where the
    settings hold none, so a setting the node does not hold is left out of
    the part."""
    held: Any = settings
    for part in path:
        if not isinstance(held, dict) or part not in held:
            return []
        held = held[part]
    return [held]


class NoUpgradePath(DocumentRefused):
    """A node is older than its block and nothing here brings it up."""


def _is_number(value: Any) -> bool:
    """JavaScript's ``typeof value === 'number'``: a bool is an ``int`` here."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def _product_rail(
    default_ordering: str, default_limit: int, cap: int
) -> Upgrade:
    def upgrade(settings: Settings) -> Settings:
        kept = dict(settings)
        ordering = kept.pop("ordering", None)
        category = kept.pop("categoryId", None)
        size = kept.pop("pageSize", None)
        kept.pop("columns", None)
        known = (
            isinstance(ordering, str) and ordering in LEGACY_PRODUCT_ORDERING
        )
        products: dict[str, Any] = {"mode": "filter"}
        if _is_number(category):
            products["categories"] = [category]
        products["ordering"] = LEGACY_PRODUCT_ORDERING[
            ordering if known else default_ordering
        ]
        products["limit"] = min(
            size if _is_number(size) else default_limit, cap
        )
        return {**kept, "products": products}

    return upgrade


def _blog_rail(default_limit: int, cap: int) -> Upgrade:
    def upgrade(settings: Settings) -> Settings:
        kept = dict(settings)
        category = kept.pop("categoryId", None)
        count = kept.pop("count", None)
        page_size = kept.pop("pageSize", None)
        size = next(
            (value for value in (page_size, count) if _is_number(value)),
            default_limit,
        )
        posts: dict[str, Any] = {"mode": "filter"}
        if _is_number(category):
            posts["category"] = category
        posts["ordering"] = "newest"
        posts["limit"] = min(size, cap)
        return {**kept, "posts": posts}

    return upgrade


def _blog_categories(limit: int) -> Upgrade:
    def upgrade(settings: Settings) -> Settings:
        return {**settings, "categories": {"limit": limit}}

    return upgrade


def _product_categories(default_limit: int) -> Upgrade:
    def upgrade(settings: Settings) -> Settings:
        kept = dict(settings)
        parent = kept.pop("parentId", None)
        limit = kept.pop("limit", None)
        size = limit if _is_number(limit) else default_limit
        categories = (
            {"mode": "children", "parent": parent, "limit": size}
            if _is_number(parent)
            else {"mode": "roots", "limit": size}
        )
        return {**kept, "categories": categories}

    return upgrade


def _offers(default_limit: int) -> Upgrade:
    def upgrade(settings: Settings) -> Settings:
        kept = dict(settings)
        limit = kept.pop("limit", None)
        size = limit if _is_number(limit) else default_limit
        return {**kept, "offers": {"limit": size}}

    return upgrade


def _hero_slide(settings: Settings) -> Settings:
    kept = dict(settings)
    if "productId" in kept:
        kept["product"] = kept.pop("productId")
    return kept


def _icon_names(catalogue: Catalogue) -> list[str]:
    """The icons the builder offers: the catalogue's ``icons`` (the
    storefront's ``BUILDER_ICONS``), whatever icon setting a block has now: a
    block may have left it since (``footer_column``)."""
    if not catalogue.icons:
        raise NoUpgradePath("the catalogue lists no icons")
    return [icon.name for icon in catalogue.icons]


def _icon_onto_list(
    settings: Settings, definition: BlockDefinition, catalogue: Catalogue
) -> Settings:
    """An icon setting was free text and takes one of a list now: a saved name
    is written as its entry (``i-lucide:shield`` is ``i-lucide-shield``, which
    the icon sets read alike) and one the list does not hold is left out, the
    setting being optional. The storefront's ``upgradeIconSetting``."""
    icon = settings.get("icon")
    if not isinstance(icon, str):
        return settings
    listed = next(
        (
            name
            for name in _icon_names(catalogue)
            if name in (icon, icon.replace(":", "-", 1))
        ),
        None,
    )
    kept = {key: value for key, value in settings.items() if key != "icon"}
    return {**kept, "icon": listed} if listed else kept


#: Every block whose ``icon`` setting took the list, at the version it had.
_ICON_ONTO_LIST = SchemaUpgrade(_icon_onto_list)


def _preset_icon(definition: BlockDefinition) -> str:
    """The icon of the block's ``default`` preset, as the catalogue states it
    (the storefront's one constant behind both the preset and the upgrade)."""
    icon = definition.presets.get("default", {}).get("icon")
    if not isinstance(icon, str):
        raise NoUpgradePath(
            f"{definition.type}'s default preset names no icon to keep"
        )
    return icon


def _keeping_a_mark(step: Upgrade | SchemaUpgrade) -> SchemaUpgrade:
    """Run *step* for a block that needs a mark, an image or an icon
    (``trust_badge``): when a setting *step* left out (an icon off the list,
    the old picture address) leaves the node with neither, the icon of the
    block's default preset (:func:`_preset_icon`) takes its place, so the node
    still passes its block's rule. A node that had no mark before the step is
    left as it is. The storefront's ``keepingAMark``."""

    def upgrade(
        settings: Settings, definition: BlockDefinition, catalogue: Catalogue
    ) -> Settings:
        upgraded = (
            step.run(settings, definition, catalogue)
            if isinstance(step, SchemaUpgrade)
            else step(settings)
        )
        left_out = any(key not in upgraded for key in settings)
        marked = "image" in upgraded or bool(upgraded.get("icon"))
        if left_out and not marked:
            return {**upgraded, "icon": _preset_icon(definition)}
        return upgraded

    return SchemaUpgrade(upgrade)


def _title_into_heading(settings: Settings) -> Settings:
    """A band's heading was two settings, and every component drew ``heading``
    first: the one it drew stays, under the one name."""
    kept = dict(settings)
    title = kept.pop("title", None)
    heading = kept.pop("heading", None)
    text = heading or title
    return {**kept, "heading": text} if text else kept


def _drop_at(
    settings: Settings, pointer: str, values: tuple[str, ...] | None = None
) -> None:
    """Drop the key at *pointer* from *settings* (in place) when it is present
    and, if *values* is given, holds one of them."""
    *path, key = pointers.parse(pointer)
    holder = _held(settings, tuple(path))
    if not holder or not isinstance(holder[0], dict) or key not in holder[0]:
        return
    if values is None or holder[0][key] in values:
        del holder[0][key]


def _leave_out(*drop: str) -> Upgrade:
    """A setting taken out of a block leaves stored documents through its next
    version: each pointer in *drop* is removed whatever value it holds, and any
    translation of it leaves the overlay with the version step
    (:func:`upgrade_translations`). The storefront's ``upgradeLeavingOut``."""

    def upgrade(settings: Settings) -> Settings:
        kept = copy.deepcopy(settings)
        for pointer in drop:
            _drop_at(kept, pointer)
        return kept

    return upgrade


def _nav_link_target(settings: Settings) -> Settings:
    """A menu link named its target by one of four settings (``page``,
    ``contentPage``, ``route`` or ``href``); it names it by ``to``, the
    builder's one link setting. A page type and a content page become the
    record link that names them, a route and an external address are the same
    link under the new name. A node that names none is left without ``to``, so
    its block refuses it as it refused it before. The storefront's
    ``upgradeNavLinkTarget``."""
    kept = {
        key: value
        for key, value in settings.items()
        if key not in ("page", "contentPage", "route", "href")
    }
    page, content_page, route, href = (
        settings.get(key) for key in ("page", "contentPage", "route", "href")
    )
    if isinstance(page, str):
        return {**kept, "to": {"ref": {"kind": "page", "id": page}}}
    if isinstance(content_page, str):
        return {
            **kept,
            "to": {"ref": {"kind": "contentPage", "id": content_page}},
        }
    if isinstance(route, str):
        return {**kept, "to": {"route": route}}
    if isinstance(href, str):
        return {**kept, "to": {"href": href}}
    return kept


def _leave_out_defaults(defaults: dict[str, str | tuple[str, ...]]) -> Upgrade:
    """A choice lost the value its section draws when the setting is left
    out (the editor's "Default"): a stored setting that holds that value
    goes, so the node draws what it drew. *defaults* names each setting by
    pointer (``/surface``, ``/products/stock`` inside a data setting) with
    that value, or the values where several draw the same look; any other
    value stays. The storefront's ``upgradeLeavingOutDefaults``."""

    def upgrade(settings: Settings) -> Settings:
        kept = copy.deepcopy(settings)
        for pointer, drawn in defaults.items():
            values = (drawn,) if isinstance(drawn, str) else drawn
            _drop_at(kept, pointer, values)
        return kept

    return upgrade


#: A band's "see all" link (``ctaText``, ``ctaLink``) became its ``button``
#: part, which the band draws as it drew the link.
_SEE_ALL_BUTTON = PartsUpgrade(
    {
        "seeAllButton": UpgradePart(
            "button@1", {"label": "/ctaText", "to": "/ctaLink"}
        )
    }
)

#: A section's two buttons (``ctaText``/``ctaLink`` and the second's) became
#: its ``primaryButton`` and ``secondaryButton`` parts.
_TWO_BUTTONS = PartsUpgrade(
    {
        "primaryButton": UpgradePart(
            "button@1", {"label": "/ctaText", "to": "/ctaLink"}
        ),
        "secondaryButton": UpgradePart(
            "button@1",
            {"label": "/secondaryCtaText", "to": "/secondaryCtaLink"},
        ),
    }
)

#: The storefront's open slot (storefront #598, PR #631): an empty ``element_group``
#: part a section takes elements into, made from none of the node's settings.
_EXTRAS_SLOT = PartsUpgrade({"extras": UpgradePart("element_group@1", {})})

#: The search band's field became its ``search`` part (storefront #627).
_SEARCH_BAR_PART = PartsUpgrade({"search": UpgradePart("search@1", {})})

#: The FAQ's contact link became its ``contactButton`` part (storefront #627).
_FAQ_CONTACT_BUTTON = PartsUpgrade(
    {"contactButton": UpgradePart("button@1", {})}
)

#: The contact panel's button became its ``primaryButton`` part (storefront #627).
_CONTACT_PANEL_BUTTON = PartsUpgrade(
    {"primaryButton": UpgradePart("button@1", {})}
)

#: A hero's two buttons and picture became its ``primaryButton``,
#: ``secondaryButton`` and ``image`` parts.
_HERO_PARTS = PartsUpgrade(
    {
        "primaryButton": UpgradePart(
            "button@1", {"label": "/ctaText", "to": "/ctaLink"}
        ),
        "secondaryButton": UpgradePart(
            "button@1",
            {"label": "/secondaryCtaText", "to": "/secondaryCtaLink"},
        ),
        "image": UpgradePart(
            "image@1",
            {
                "image": "/image",
                "mobileImage": "/mobileImage",
                "decorative": "/imageDecorative",
            },
        ),
    }
)


def _artworks_into_slides(node: dict[str, Any], node_id: str) -> dict[str, Any]:
    """Version 3 of the hero carousel could hold flat lists instead of slides:
    the desk's ``artworks``, a phone's own at the same positions in
    ``mobileArtworks``, and one ``link`` for them all. In version 4 each is a
    slide of its picture alone, whose primary button holds the link and no
    label. Where a slide shows, the lists go without one: the shared section
    drew the slides alone. (webside's own, until storefront #837, drew the
    lists alone.) The storefront's ``upgradeArtworksIntoSlides``."""
    kept = dict(node["settings"])
    desk, phone = (
        value if isinstance(value, list) else []
        for value in (
            kept.pop("artworks", None),
            kept.pop("mobileArtworks", None),
        )
    )
    link = {"to": kept.pop("link")} if "link" in kept else {}
    blocks = node.get("blocks") or {}
    shows = any(not slide.get("disabled") for slide in blocks.values())
    count = 0 if shows else max(len(desk), len(phone))
    if count == 0:
        return {**node, "settings": kept}

    # A number whose id a hidden slide already has is passed over.
    free = (
        slide_id
        for number in itertools.count(1)
        if (slide_id := static_child_id(node_id, f"slide{number}"))
        not in blocks
    )
    slides: dict[str, Any] = {}
    for index, slide_id in enumerate(itertools.islice(free, count)):
        picture = {
            name: held[index]
            for name, held in (("image", desk), ("mobileImage", phone))
            if index < len(held)
        }
        parts = {
            static_child_id(slide_id, slot): {"type": type_, "settings": held}
            for slot, type_, held in (
                ("primaryButton", "button@1", copy.deepcopy(link)),
                ("secondaryButton", "button@1", {}),
                ("image", "image@1", picture),
            )
        }
        slides[slide_id] = {
            "type": "hero_slide@4",
            "settings": {},
            "blocks": parts,
            "blockOrder": list(parts),
        }
    return {
        **node,
        "settings": kept,
        "blocks": {**blocks, **slides},
        "blockOrder": [*(node.get("blockOrder") or []), *slides],
    }


_SURFACE = {"/surface": "default"}
_RAIL = {"/surface": "default", "/products/stock": "any"}


#: ``{block type: {version: the upgrade to the next one}}``, with the arguments
#: of each block's ``upgrade`` in the storefront's ``app/blocks/*.block.ts``.
UPGRADES: dict[
    str, dict[int, Upgrade | SchemaUpgrade | PartsUpgrade | NodeUpgrade]
] = {
    "featured_products": {
        1: _product_rail("featured", 8, 24),
        2: _title_into_heading,
        3: _leave_out_defaults(_RAIL),
        4: _SEE_ALL_BUTTON,
    },
    "products_grid": {
        1: _product_rail("featured", 8, 24),
        2: _title_into_heading,
        3: _leave_out_defaults(_RAIL),
        4: _SEE_ALL_BUTTON,
    },
    "products_slider": {
        1: _product_rail("newest", 8, 24),
        2: _title_into_heading,
        3: _leave_out_defaults(_RAIL),
        4: _SEE_ALL_BUTTON,
    },
    "blog_posts_grid": {
        1: _blog_rail(3, 24),
        2: _ICON_ONTO_LIST,
        3: _leave_out_defaults(_SURFACE),
        4: _SEE_ALL_BUTTON,
    },
    "blog_posts_list": {
        1: _blog_rail(3, 24),
        2: _leave_out_defaults(_SURFACE),
        3: _SEE_ALL_BUTTON,
    },
    "blog_posts_carousel": {
        1: _blog_rail(6, 12),
        2: _leave_out_defaults(_SURFACE),
        3: _SEE_ALL_BUTTON,
    },
    "blog_categories": {
        1: _blog_categories(10),
        2: _leave_out_defaults({"/layout": "slider"}),
        3: _SEE_ALL_BUTTON,
    },
    "product_categories": {
        1: _product_categories(8),
        2: _leave_out_defaults({**_SURFACE, "/layout": ("tiles", "grid")}),
        3: PartsUpgrade({"seeAllButton": UpgradePart("button@1", {})}),
    },
    "offers_preview": {
        1: _offers(3),
        2: _title_into_heading,
        3: _leave_out_defaults({"/surface": "ink"}),
        4: _SEE_ALL_BUTTON,
    },
    "hero_slide": {
        1: _hero_slide,
        2: _leave_out("/imageUrl", "/mobileImageUrl", "/alt"),
        3: _HERO_PARTS,
    },
    "hero_showcase": {
        1: _TWO_BUTTONS,
        2: PartsUpgrade(
            {
                "image": UpgradePart(
                    "image@1",
                    {
                        "image": "/image",
                        "mobileImage": "/mobileImage",
                        "decorative": "/imageDecorative",
                        "link": "/imageLink",
                    },
                ),
                "search": UpgradePart(
                    "search@1",
                    {"placeholder": "/searchPlaceholder"},
                    shown_by="/showSearch",
                ),
            }
        ),
        3: _EXTRAS_SLOT,
    },
    "loyalty_hero": {1: _TWO_BUTTONS},
    "contact_panel": {1: _title_into_heading, 2: _CONTACT_PANEL_BUTTON},
    "cta_banner": {
        1: _title_into_heading,
        2: _leave_out_defaults(_SURFACE),
        3: PartsUpgrade(
            {
                "primaryButton": UpgradePart(
                    "button@1",
                    {"label": "/buttonText", "to": "/buttonLink"},
                )
            }
        ),
        4: _EXTRAS_SLOT,
    },
    "hero_banner": {
        1: _title_into_heading,
        2: _leave_out_defaults(
            {"/decor": "none", "/align": "center", "/theme": "auto"}
        ),
        3: _leave_out("/imageUrl", "/mobileImageUrl", "/imageAlt"),
        4: _HERO_PARTS,
    },
    "media_text": {
        1: _title_into_heading,
        2: _leave_out_defaults(
            {**_SURFACE, "/imagePosition": "left", "/decor": "none"}
        ),
        3: _leave_out("/imageUrl"),
        4: PartsUpgrade(
            {
                "image": UpgradePart(
                    "image@1",
                    {"image": "/image", "decorative": "/imageDecorative"},
                ),
                "primaryButton": UpgradePart(
                    "button@1", {"label": "/ctaText", "to": "/ctaLink"}
                ),
            }
        ),
    },
    "newsletter_signup": {
        1: _title_into_heading,
        2: _leave_out_defaults({"/surface": "muted"}),
    },
    "recently_viewed": {1: _title_into_heading},
    "story_timeline": {
        1: _title_into_heading,
        2: _leave_out_defaults(_SURFACE),
    },
    "testimonials": {
        1: _title_into_heading,
        2: _leave_out_defaults(_SURFACE),
    },
    "trust_badges": {
        1: _title_into_heading,
        2: _leave_out_defaults(_SURFACE),
    },
    "business_hours": {1: _leave_out_defaults(_SURFACE)},
    "divider": {1: _leave_out_defaults({"/variant": "line"})},
    "faq": {1: _leave_out_defaults(_SURFACE), 2: _FAQ_CONTACT_BUTTON},
    "features_grid": {
        1: _leave_out_defaults({**_SURFACE, "/decor": "none"}),
        2: PartsUpgrade(
            {
                "seeAllButton": UpgradePart(
                    "button@1",
                    {"label": "/ctaText", "to": "/ctaLink"},
                ),
                "promptButton": UpgradePart(
                    "button@1",
                    {"label": "/prompt/ctaText", "to": "/prompt/ctaLink"},
                ),
            }
        ),
    },
    "gallery_image": {1: _leave_out("/src", "/alt")},
    "hero_carousel": {
        1: _leave_out_defaults({"/aspect": "wide"}),
        2: _leave_out("/images", "/mobileImages"),
        3: NodeUpgrade(_artworks_into_slides),
    },
    "image_gallery": {1: _leave_out_defaults(_SURFACE)},
    "location_map": {1: _leave_out_defaults(_SURFACE)},
    "search_bar": {1: _SEARCH_BAR_PART},
    "spacer": {1: _leave_out_defaults({"/height": "md"})},
    "stats_strip": {1: _leave_out_defaults({"/surface": "muted"})},
    "store_assurances": {1: _leave_out_defaults(_SURFACE)},
    "feature_item": {1: _ICON_ONTO_LIST},
    "footer_column": {1: _ICON_ONTO_LIST, 2: _leave_out("/icon")},
    "nav_link": {1: _ICON_ONTO_LIST, 2: _nav_link_target},
    "testimonial": {1: _leave_out("/avatar")},
    "timeline_entry": {1: _ICON_ONTO_LIST},
    "trust_badge": {
        1: _keeping_a_mark(_ICON_ONTO_LIST),
        2: _keeping_a_mark(_leave_out("/imageUrl")),
    },
}


def upgrade_node(
    node: dict[str, Any],
    definition: BlockDefinition,
    node_id: str,
    catalogue: Catalogue,
) -> dict[str, Any]:
    """*node*, whose id is *node_id*, at the current version of its block,
    *definition*, in *catalogue*. A step that makes children derives their ids
    from *node_id*. Its older children are left to :func:`upgrade_document`, as the
    storefront's ``upgradeNode`` leaves them to the walk over the document."""
    current = definition.version
    match = VERSIONED_TYPE.match(node["type"])
    if match is None:
        raise NoUpgradePath(f"{node['type']} is not <type>@<version>")
    name, written = match.group(1), int(match.group(2))
    if written >= current:
        return node
    body = copy.deepcopy(node)
    for version in range(written, current):
        step = UPGRADES.get(name, {}).get(version)
        if step is None:
            raise NoUpgradePath(f"no upgrade from {name}@{version}")
        if isinstance(step, PartsUpgrade | NodeUpgrade):
            body = step.run(body, node_id)
        elif isinstance(step, SchemaUpgrade):
            body = {
                **body,
                "settings": step.run(body["settings"], definition, catalogue),
            }
        else:
            body = {**body, "settings": step(body["settings"])}
    return {**body, "type": f"{name}@{current}"}


def _moved(
    translatable: tuple[str, ...],
    read: dict[str, Any],
    draft: dict[str, Any],
    kept: dict[str, Any],
) -> dict[str, Any]:
    """What a language reads (*read*, the settings upgraded from its own
    text) against the draft's upgraded settings (*draft*): an entry where the
    language reads something else, or where it already translated that
    setting (*kept*); never an empty one."""
    moved: dict[str, Any] = {}
    for declared in translatable:
        pattern = pointers.parse(declared)
        drafted = dict(pointers.walk(draft, pattern))
        for path, value in pointers.walk(read, pattern):
            pointer = pointers.format_path(path)
            if value not in ("", []) and (
                pointer in kept or value != drafted.get(path)
            ):
                moved[pointer] = value
    return moved


def upgrade_translations(
    node: dict[str, Any],
    node_id: str,
    definition: BlockDefinition,
    translations: dict[str, Any],
    catalogue: Catalogue,
) -> dict[str, dict[str, Any]]:
    """One language's *translations* of *node* (id *node_id*), once it is at
    its block's current version, by node id: the node's own, and those of the
    static parts an upgrade made (a setting moved into a part takes its
    translations along). What a language reads is the upgrade of its own
    settings, so a translation follows whatever an upgrade does to its setting
    (a rename, a merge, a move into a part, the setting taken out) and no
    upgrade has to state it. An entry is kept where the language reads
    something other than the draft's upgraded text, or where the node already
    translated that setting; a new entry that only repeats the draft's text is
    left out, since the setting falls back to that text anyway. A node left
    with no entry is left out. The storefront's ``upgradeNodeTranslations``,
    held to the same cases."""
    upgraded = upgrade_node(node, definition, node_id, catalogue)
    if upgraded is node:
        return {node_id: translations}
    translated = upgrade_node(
        {**node, "settings": localised(node["settings"], translations)},
        definition,
        node_id,
        catalogue,
    )
    entries = {
        node_id: _moved(
            definition.translatable,
            translated["settings"],
            upgraded["settings"],
            translations,
        )
    }
    before = node.get("blocks") or {}
    for child_id, child in (translated.get("blocks") or {}).items():
        if child_id in before:
            continue
        match = VERSIONED_TYPE.match(child["type"])
        child_definition = catalogue.get(match.group(1)) if match else None
        if child_definition is None:
            continue
        # A part is made at the version its step was written for; its
        # block's translatable settings are read at the block's current one.
        entries[child_id] = _moved(
            child_definition.translatable,
            upgrade_node(child, child_definition, child_id, catalogue)[
                "settings"
            ],
            upgrade_node(
                upgraded["blocks"][child_id],
                child_definition,
                child_id,
                catalogue,
            )["settings"],
            {},
        )
    return {key: value for key, value in entries.items() if value}


def nodes_of(holder: dict[str, Any], key: str) -> Iterator[tuple[dict, str]]:
    """``(the mapping that holds it, its id)`` of every node under *key*."""
    for node_id, node in (holder.get(key) or {}).items():
        yield holder[key], node_id
        if isinstance(node, dict):
            yield from nodes_of(node, "blocks")


def upgrade_document(
    key: str, data: dict[str, Any], i18n: dict[str, Any], catalogue: Catalogue
) -> tuple[dict[str, Any], dict[str, Any], Counter[str]]:
    """Copies of document *data* of *key* with every node at its block's
    current version and its page's anchor in it (``anchors.with_anchor``), and
    of its overlay *i18n* moved with them; and what moved: how many nodes of
    each older ``type@version``, and the anchor the document gained. A node is upgraded before its children, which are
    then read from the upgraded node, so the static parts an upgrade makes are
    brought to their own block's current version too. A node of a block the
    catalogue does not list stays as it is: that is for the validation to
    refuse, not for an upgrade to guess at."""
    upgraded = copy.deepcopy(data)
    before: dict[str, tuple[dict[str, Any], BlockDefinition]] = {}
    moved: Counter[str] = Counter()
    sections = upgraded.get("sections") or {}
    pending: list[tuple[dict[str, Any], str]] = [
        (sections, node_id) for node_id in sections
    ]
    while pending:
        holder, node_id = pending.pop(0)
        node = holder[node_id]
        if not isinstance(node, dict):
            continue
        versioned = node.get("type")
        match = (
            VERSIONED_TYPE.match(versioned)
            if isinstance(versioned, str)
            else None
        )
        definition = catalogue.get(match.group(1)) if match else None
        if (
            match is not None
            and definition is not None
            and int(match.group(2)) < definition.version
        ):
            before[node_id] = (node, definition)
            node = holder[node_id] = upgrade_node(
                node, definition, node_id, catalogue
            )
            moved[versioned] += 1
        blocks = node.get("blocks")
        if isinstance(blocks, dict):
            pending.extend((blocks, child_id) for child_id in blocks)
    try:
        whole = with_anchor(key, upgraded, catalogue)
    except AnchorPlaceUnknown as exc:
        raise NoUpgradePath(str(exc)) from exc
    if whole is not upgraded:
        anchor = catalogue.anchor_of(key)
        assert anchor is not None  # it was just added
        moved[f"{key} gained {anchor.versioned_type}"] += 1
    return whole, _upgraded_overlay(i18n, before, catalogue), moved


def _upgraded_overlay(
    i18n: dict[str, Any],
    before: dict[str, tuple[dict[str, Any], BlockDefinition]],
    catalogue: Catalogue,
) -> dict[str, Any]:
    """A copy of overlay *i18n* with the nodes in *before* moved, the
    translations of the static parts their upgrades made included; a node or a
    language left with no translation goes. What is not a moved node (a node
    already current, the document's own settings) stays as it is."""
    upgraded: dict[str, Any] = {}
    for locale, per_node in i18n.items():
        kept: dict[str, Any] = {}
        for node_id, translations in per_node.items():
            if node_id in before:
                node, definition = before[node_id]
                kept.update(
                    upgrade_translations(
                        node, node_id, definition, translations, catalogue
                    )
                )
            elif translations:
                kept[node_id] = copy.deepcopy(translations)
        if kept:
            upgraded[locale] = kept
    return upgraded
