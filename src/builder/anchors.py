"""A page's anchor: the section that is its working part.

The contact page's form, the withdrawal the law asks every store to offer: a
section of the page's document like any other, which the storefront's catalogue
names (``anchorOf``, ``storefront.Catalogue.anchors``), and which a stored
document holds exactly once, at the top level and shown. A section group may
have one too (``groupAnchors``): the footer's holds what the law wants on every
page (the seller's identity, the way to withdraw, the consent settings), so a
store puts its own sections above and below it and never loses it. Two rules
live here:

* :func:`anchor_issues`, what a save, a publish and every release of a stored
  version refuse;
* :func:`with_anchor`, what gives a document stored before its page had an
  anchor the one it lacks, where the storefront draws it on such a page
  (``withPageAnchor``, ``shared/utils/pageAnchor.ts``): a product or a post
  first, a form last, as the catalogue says (``templatesAnchorFirst``).
  ``tests/fixtures/builder/template-cases.json`` holds the cases.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from typing import Any

from builder import pointers
from builder.errors import Issue, message_for
from builder.storefront import (
    NODE_ID_MAX_LENGTH,
    BlockDefinition,
    Catalogue,
    place_of,
    sections_of_type,
    static_child_id,
)


def anchor_issues(
    key: str, data: dict[str, Any], catalogue: Catalogue
) -> list[Issue]:
    """What is wrong with the anchor of document *key*; nothing for a page
    that has none. ``params`` names the section and the page."""
    anchor = catalogue.anchor_of(key)
    if anchor is None:
        return []
    params = {"type": anchor.type, "template": place_of(key)}

    def issue(path: str, code: str) -> Issue:
        return Issue(
            path=path,
            code=code,
            message=message_for(code, params, ""),
            params=params,
        )

    held = [
        (pointers.format_path(("sections", node_id)), node)
        for node_id, node in sections_of_type(data, anchor.type)
    ]
    if not held:
        return [issue("/sections", "anchor_missing")]
    return [
        issue(f"{where}/disabled", "anchor_hidden")
        for where, node in held
        if node.get("disabled")
    ] + [issue(where, "anchor_repeated") for where, _node in held[1:]]


def _node_ids(nodes: Any) -> Iterator[str]:
    if isinstance(nodes, dict):
        for node_id, node in nodes.items():
            yield node_id
            if isinstance(node, dict):
                yield from _node_ids(node.get("blocks"))


def _with_id(
    node: dict[str, Any], old: str, new: str, anchor: BlockDefinition
) -> dict[str, Any]:
    """A copy of *node*, an anchor whose id was *old*, for the id *new*: the
    ids of its static parts are derived from its own, so they follow."""
    ids = {
        static_child_id(old, slot): static_child_id(new, slot)
        for slot in anchor.static_children
    }
    copied = copy.deepcopy(node)
    if "blocks" in copied:
        copied["blocks"] = {
            ids.get(child_id, child_id): child
            for child_id, child in copied["blocks"].items()
        }
    if "blockOrder" in copied:
        copied["blockOrder"] = [
            ids.get(child_id, child_id) for child_id in copied["blockOrder"]
        ]
    return copied


class AnchorPlaceUnknown(Exception):
    """The catalogue does not say where a missing anchor goes, so none is
    added: a guess would move a store's sections to the other side of it."""


def with_anchor(
    key: str, data: dict[str, Any], catalogue: Catalogue
) -> dict[str, Any]:
    """Document *data* of *key* with its page's anchor: *data* itself when it
    holds one or the page has none, else a copy with the anchor of the page's
    default document (``templateDefaults``). It goes before the document's
    sections on the pages the catalogue lists for it (``templatesAnchorFirst``:
    a product, a post), and after them on the others; without the list a
    document that has sections raises :exc:`AnchorPlaceUnknown`. An anchor that
    is hidden or there twice is left for :func:`anchor_issues` to refuse.

    The anchor keeps the id it has in the default, unless another node of the
    document has taken it: ids are unique across a document. Its static parts
    take theirs from it (:func:`_with_id`)."""
    anchor = catalogue.anchor_of(key)
    if anchor is None or sections_of_type(data, anchor.type):
        return data
    place = place_of(key)
    first = catalogue.templates_anchor_first
    if first is None and data["order"]:
        raise AnchorPlaceUnknown(
            f"the storefront's catalogue does not say where a missing "
            f"{anchor.type} goes (templatesAnchorFirst)"
        )
    default = catalogue.template_defaults[place]
    ((node_id, node),) = sections_of_type(default, anchor.type)
    taken, free, count = set(_node_ids(data["sections"])), node_id, 1
    while not taken.isdisjoint(
        (free, *(static_child_id(free, s) for s in anchor.static_children))
    ):
        count += 1
        suffix = f"_{count}"
        free = node_id[: NODE_ID_MAX_LENGTH - len(suffix)] + suffix
    return {
        **data,
        "sections": {
            **data["sections"],
            free: _with_id(node, node_id, free, anchor),
        },
        "order": [free, *data["order"]]
        if first and place in first
        else [*data["order"], free],
    }
