"""What each step of a block's upgrade does.

The storefront writes a block's next version once, as steps that are data
(a block's ``upgrade`` in the catalogue: the steps from each older version to
the one after it), and runs them when it reads an older node. This module runs
the same steps on what is stored (``builder.block_upgrades``), so a new version
of a block needs nothing here, and only a new KIND of step does.

Both sides are held to ``tests/fixtures/builder/upgrade-cases.json``, a pinned
copy of the storefront's cases (``shared/builder/upgradeSteps.ts`` is the other
half, step for step).

A step that finds nothing to work on changes nothing: the setting is then left
out, or as it was. A step this module does not know, or one that says more or
less than it reads, raises :class:`NoUpgradePath` and is never passed over:
what is stored would come out as no storefront reads it.
"""

from __future__ import annotations

import copy
import itertools
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from builder import pointers
from builder.document_rewrite import DocumentRefused
from builder.storefront import static_child_id

type Settings = dict[str, Any]
#: A step as the catalogue states it: its kind under ``do``, and what it reads.
type Step = Mapping[str, Any]
#: A node without its ``type``.
type Body = dict[str, Any]
type Path = tuple[str, ...]


class NoUpgradePath(DocumentRefused):
    """A stored node that no step reaches the current version from."""


@dataclass(frozen=True, slots=True)
class Context:
    """What a step may read besides the node's settings."""

    #: The node's own id, from which its parts' ids derive.
    node_id: str
    #: The icons the catalogue lists (``icons``, the storefront's
    #: ``BUILDER_ICONS``), by name.
    icons: tuple[str, ...]
    #: The settings as they were when this version's steps began.
    before: Settings


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _number_or(value: Any, other: Any) -> Any:
    return value if _is_number(value) else other


def _held(settings: Any, path: Path) -> list[Any]:
    """The value at *path*, as ``[value]``, or ``[]`` where there is none."""
    for key in path:
        if not isinstance(settings, dict) or key not in settings:
            return []
        settings = settings[key]
    return [settings]


def _at(settings: Settings, pointer: str) -> list[Any]:
    return _held(settings, pointers.parse(pointer))


def _without(settings: Settings, path: Path) -> Settings:
    """*settings* without the key at *path*; an object setting keeps its
    other keys."""
    key, *rest = path
    if key not in settings:
        return settings
    if not rest:
        return {name: held for name, held in settings.items() if name != key}
    inner = settings[key]
    if not isinstance(inner, dict):
        return settings
    return {**settings, key: _without(inner, tuple(rest))}


def _with(settings: Settings, path: Path, value: Any) -> Settings:
    """*settings* with *value* at *path*, in objects made on the way; as they
    were where something else than an object is in the way."""
    key, *rest = path
    if not rest:
        return {**settings, key: value}
    inner = settings.get(key, {})
    if not isinstance(inner, dict):
        return settings
    return {**settings, key: _with(inner, tuple(rest), value)}


def _leaving(settings: Settings, pointers_: Iterable[str]) -> Settings:
    for pointer in pointers_:
        settings = _without(settings, pointers.parse(pointer))
    return settings


def _drop(settings: Settings, step: Step, _context: Context) -> Settings:
    return _leaving(settings, [step["at"]])


def _rename(settings: Settings, step: Step, _context: Context) -> Settings:
    """The setting under its new name. What the new name holds already wins;
    an empty text holds nothing, and ``False``, ``0`` and ``null`` do."""
    held = [*_at(settings, step["to"]), *_at(settings, step["at"])]
    value = next(([value] for value in held if value != ""), [])
    kept = _leaving(settings, [step["at"], step["to"]])
    return _with(kept, pointers.parse(step["to"]), value[0]) if value else kept


def _map(settings: Settings, step: Step, _context: Context) -> Settings:
    """A value under its new name, or gone (``null``), for the values the step
    lists; any other stays."""
    held = _at(settings, step["at"])
    if (
        not held
        or not isinstance(held[0], str)
        or held[0] not in step["values"]
    ):
        return settings
    value = step["values"][held[0]]
    if value is None:
        return _leaving(settings, [step["at"]])
    return _with(settings, pointers.parse(step["at"]), value)


def _set(settings: Settings, step: Step, _context: Context) -> Settings:
    if _at(settings, step["at"]):
        return settings
    return _with(settings, pointers.parse(step["at"]), step["value"])


def _icon(settings: Settings, _step: Step, context: Context) -> Settings:
    """An icon was free text: a name of the list of then is written as its
    entry (``i-lucide:shield`` is ``i-lucide-shield``, which the icon sets
    read alike), and any other goes, the setting being optional."""
    icon = settings.get("icon")
    if not isinstance(icon, str):
        return settings
    if not context.icons:
        raise NoUpgradePath("the catalogue lists no icons")
    spelled = (icon, icon.replace(":", "-", 1))
    listed = next((name for name in context.icons if name in spelled), None)
    kept = _leaving(settings, ["/icon"])
    return {**kept, "icon": listed} if listed else kept


def _mark(settings: Settings, step: Step, context: Context) -> Settings:
    """A block that needs a mark, an image or an icon: where this version's
    steps left a setting out and the node has neither, it takes the step's
    icon. A node that had no mark before them is left as it is."""
    left_out = any(key not in settings for key in context.before)
    if left_out and "image" not in settings and not settings.get("icon"):
        return {**settings, "icon": step["icon"]}
    return settings


def _nav_link(settings: Settings, _step: Step, _context: Context) -> Settings:
    """A menu link named its target by one of four settings; it names it by
    ``to``, the builder's one link setting. The first that is a text wins. A
    node that names none is left without ``to``, so its block refuses it as it
    refused it before."""
    kept = _leaving(settings, ["/page", "/contentPage", "/route", "/href"])
    for name in ("page", "contentPage", "route", "href"):
        target = settings.get(name)
        if isinstance(target, str):
            to = (
                {"ref": {"kind": name, "id": target}}
                if name in ("page", "contentPage")
                else {name: target}
            )
            return {**kept, "to": to}
    return kept


#: What the first product rails called their orderings, and what each one
#: sorted by. ``featured`` was the view count, not an arrangement of the
#: merchant's.
_FIRST_ORDERINGS = {
    "featured": "mostViewed",
    "newest": "newest",
    "popular": "mostLiked",
    "discounted": "discounted",
    "rating": "topRated",
}


def _product_rail(
    settings: Settings, step: Step, _context: Context
) -> Settings:
    """``ordering``, ``categoryId`` and ``pageSize`` become the ``products``
    data setting. ``columns`` never changed what was drawn: the page size
    always won."""
    ordering, category = settings.get("ordering"), settings.get("categoryId")
    if not isinstance(ordering, str) or ordering not in _FIRST_ORDERINGS:
        ordering = step["ordering"]
    limit = _number_or(settings.get("pageSize"), step["limit"])
    return {
        **_leaving(
            settings, ["/ordering", "/categoryId", "/pageSize", "/columns"]
        ),
        "products": {
            "mode": "filter",
            **({"categories": [category]} if _is_number(category) else {}),
            "ordering": _FIRST_ORDERINGS[ordering],
            "limit": min(limit, step["most"]),
        },
    }


def _blog_rail(settings: Settings, step: Step, _context: Context) -> Settings:
    category = settings.get("categoryId")
    limit = _number_or(
        settings.get("pageSize"),
        _number_or(settings.get("count"), step["limit"]),
    )
    return {
        **_leaving(settings, ["/categoryId", "/count", "/pageSize"]),
        "posts": {
            "mode": "filter",
            **({"category": category} if _is_number(category) else {}),
            "ordering": "newest",
            "limit": min(limit, step["most"]),
        },
    }


def _product_categories(
    settings: Settings, step: Step, _context: Context
) -> Settings:
    parent = settings.get("parentId")
    return {
        **_leaving(settings, ["/parentId", "/limit"]),
        "categories": {
            **(
                {"mode": "children", "parent": parent}
                if _is_number(parent)
                else {"mode": "roots"}
            ),
            "limit": _number_or(settings.get("limit"), step["limit"]),
        },
    }


def _with_children(body: Body, children: Mapping[str, Any]) -> Body:
    """*body* with *children* as its last ones; one it has already stays as
    it is."""
    held = body.get("blocks") or {}
    made = {id_: node for id_, node in children.items() if id_ not in held}
    return {
        **body,
        "blocks": {**held, **made},
        "blockOrder": [*(body.get("blockOrder") or []), *made],
    }


def _part(body: Body, step: Step, context: Context) -> Body:
    """A static part, made from the settings of the node it names by pointer,
    which leave the node (an object setting keeps its other keys). With
    ``shownBy`` the part is disabled unless that setting was ``True``."""
    settings, shown_by = body["settings"], step.get("shownBy")
    made: dict[str, Any] = {
        "type": step["type"],
        "settings": {
            name: value
            for name, pointer in step["settings"].items()
            for value in _at(settings, pointer)
        },
    }
    taken = list(step["settings"].values())
    if shown_by is not None:
        taken.append(shown_by)
        if not any(held is True for held in _at(settings, shown_by)):
            made["disabled"] = True
    return _with_children(
        {**body, "settings": _leaving(settings, taken)},
        {static_child_id(context.node_id, step["slot"]): made},
    )


def _artworks(body: Body, _step: Step, context: Context) -> Body:
    """The hero carousel's flat lists as slides: the desk's ``artworks``, a
    phone's own at the same positions in ``mobileArtworks``, and one ``link``
    for them all. Each is a slide of its picture alone, whose primary button
    holds the link and no label. Slides that show won over the lists, so with
    any of them the lists go without a slide."""
    settings, blocks = body["settings"], body.get("blocks") or {}
    desk, phone = (
        held if isinstance(held := settings.get(name), list) else []
        for name in ("artworks", "mobileArtworks")
    )
    link = {"to": settings["link"]} if "link" in settings else {}
    body = {
        **body,
        "settings": _leaving(
            settings, ["/artworks", "/mobileArtworks", "/link"]
        ),
    }
    shows = any(not slide.get("disabled") for slide in blocks.values())
    count = 0 if shows else max(len(desk), len(phone))
    if count == 0:
        return body

    # A number whose id a hidden slide already has is passed over.
    free = (
        slide_id
        for number in itertools.count(1)
        if (slide_id := static_child_id(context.node_id, f"slide{number}"))
        not in blocks
    )
    slides: dict[str, Any] = {}
    for index, slide_id in enumerate(itertools.islice(free, count)):
        picture = {
            name: pictures[index]
            for name, pictures in (("image", desk), ("mobileImage", phone))
            if index < len(pictures)
        }
        parts = {
            static_child_id(slide_id, slot): {"type": type_, "settings": held}
            for slot, type_, held in (
                ("primaryButton", "button@1", copy.deepcopy(link)),
                ("secondaryButton", "button@1", {}),
                ("image", "image@1", picture),
            )
        }
        slides[slide_id] = _with_children(
            {"type": "hero_slide@4", "settings": {}}, parts
        )
    return _with_children(body, slides)


type _Run = Callable[[Any, Step, Context], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class _Kind:
    run: _Run
    #: What the step says besides ``do``: all of it, and what it may add.
    keys: frozenset[str] = frozenset()
    optional: frozenset[str] = frozenset()
    #: Whether it is given the node's body, to make children, and not its
    #: settings alone.
    whole: bool = False


_KINDS: dict[str, _Kind] = {
    "drop": _Kind(_drop, frozenset({"at"})),
    "rename": _Kind(_rename, frozenset({"at", "to"})),
    "map": _Kind(_map, frozenset({"at", "values"})),
    "set": _Kind(_set, frozenset({"at", "value"})),
    "part": _Kind(
        _part,
        frozenset({"slot", "type", "settings"}),
        optional=frozenset({"shownBy"}),
        whole=True,
    ),
    "icon": _Kind(_icon),
    "mark": _Kind(_mark, frozenset({"icon"})),
    "navLink": _Kind(_nav_link),
    "productRail": _Kind(
        _product_rail, frozenset({"ordering", "limit", "most"})
    ),
    "blogRail": _Kind(_blog_rail, frozenset({"limit", "most"})),
    "productCategories": _Kind(_product_categories, frozenset({"limit"})),
    "artworks": _Kind(_artworks, whole=True),
}


def _kind_of(step: Step) -> _Kind:
    """The kind of *step*, which says all this module reads and no more: a
    word of a newer storefront's may change what the step does."""
    kind = _KINDS.get(step.get("do", ""))
    if kind is None:
        raise NoUpgradePath(
            f"this release does not know the upgrade step {step.get('do')!r}"
        )
    said = step.keys() - {"do"}
    if not kind.keys <= said <= kind.keys | kind.optional:
        raise NoUpgradePath(
            f"the upgrade step {step['do']!r} says {sorted(said)}, and this "
            f"release reads {sorted(kind.keys | kind.optional)}"
        )
    return kind


def run_steps(
    body: Body, steps: Iterable[Step], node_id: str, icons: tuple[str, ...]
) -> Body:
    """A node's *body* one version on: *steps*, one after the other. *body* is
    not changed. The storefront's ``runUpgradeSteps``."""
    context = Context(node_id=node_id, icons=icons, before=body["settings"])
    for step in steps:
        kind = _kind_of(step)
        body = (
            kind.run(body, step, context)
            if kind.whole
            else {
                **body,
                "settings": kind.run(body["settings"], step, context),
            }
        )
    return body
