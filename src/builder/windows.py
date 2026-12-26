"""The window a button of a page opens: a node of the same document.

The catalogue marks a setting that names another node with ``x-builder-node``
in its schema, the block types that node may be (a button's
``action.window``: ``modal``, ``slideover``). Whether the node is there is
a fact of the document alone, so it is settled when the document is
validated: a target that is not there joins the version's ``refs`` under
``references.WINDOW``, and every check of a release finds it there with the
records that are gone (``references.missing``). A target that is there
needs no row: a version never changes.

"There" is what the storefront's editor offers for the button
(``Builder/ActionField.vue``): a node of the document, of one of the types,
that the button does not itself stand in, which is open already when the
button is pressed. A hidden or an empty window is there. The page draws no
button for one, and the editor says why beside the button, but hiding a
window for a while must not keep the whole page from being published.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from builder import pointers

#: The JSON Schema keyword of a setting that names a node of its document.
MARKER = "x-builder-node"


@dataclass(frozen=True, slots=True)
class NodeTarget:
    """A setting's node: which, of which types, the path of the setting, and
    the nodes the setting stands in, its own among them."""

    target: str
    types: frozenset[str]
    path: pointers.Path
    around: tuple[str | int, ...]


def node_pointers(
    schema: Any, prefix: tuple[str, ...] = ()
) -> dict[str, frozenset[str]]:
    """``{pointer: block types}`` of the settings *schema* marks (``*`` for a
    list's elements). *schema* is written out in full
    (``builder.short_form``). A marker that lists no types is a catalogue
    bug, refused when the catalogue is read."""
    if not isinstance(schema, dict):
        return {}
    found: dict[str, frozenset[str]] = {}
    if MARKER in schema:
        types = schema[MARKER]
        pointer = pointers.format_path(prefix)
        if not (
            isinstance(types, list)
            and types
            and all(isinstance(name, str) and name for name in types)
        ):
            raise ValueError(f"{MARKER} at {pointer} lists no block types")
        found[pointer] = frozenset(types)
    for name, sub in (schema.get("properties") or {}).items():
        found |= node_pointers(sub, (*prefix, name))
    found |= node_pointers(schema.get("items"), (*prefix, pointers.WILDCARD))
    for combinator in ("anyOf", "oneOf", "allOf"):
        for sub in schema.get(combinator) or ():
            found |= node_pointers(sub, prefix)
    return found


def targets_of(
    marked: dict[str, frozenset[str]], settings_: Any, node: pointers.Path
) -> Iterator[NodeTarget]:
    """The nodes named by the settings of the node at *node*
    (``/sections/<id>/blocks/<id>/...``), by its block's *marked* settings. A
    value that is no text is the schema's to refuse."""
    for pattern, types in marked.items():
        for path, value in pointers.walk(settings_, pointers.parse(pattern)):
            if isinstance(value, str):
                yield NodeTarget(
                    value, types, (*node, "settings", *path), node[1::2]
                )


def lost(
    targets: Iterable[NodeTarget], types_by_id: dict[str, str]
) -> Iterator[NodeTarget]:
    """Those of *targets* that are not there. *types_by_id* is the block type
    of every node of the document."""
    for each in targets:
        is_there = types_by_id.get(each.target) in each.types
        if not is_there or each.target in each.around:
            yield each
