"""A page's anchor: the section that is its working part.

The contact page's form, the withdrawal the law asks every store to offer: a
section of the page's document like any other, which the storefront's catalogue
names (``anchorOf``, ``storefront.Catalogue.anchors``), and which a stored
document holds exactly once, at the top level and shown. Two rules live here:

* :func:`anchor_issues`, what a save, a publish and every release of a stored
  version refuse;
* :func:`with_anchor`, what gives a document stored before its page had an
  anchor the one it lacks. The storefront draws such a page with the anchor at
  the end (``withPageAnchor``, ``shared/utils/pageAnchor.ts``), so that is
  where it goes. ``tests/fixtures/builder/template-cases.json`` holds the cases.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from typing import Any

from builder import pointers
from builder.errors import Issue, message_for
from builder.storefront import (
    NODE_ID_MAX_LENGTH,
    Catalogue,
    page_type_of,
    sections_of_type,
)


def anchor_issues(
    key: str, data: dict[str, Any], catalogue: Catalogue
) -> list[Issue]:
    """What is wrong with the anchor of document *key*; nothing for a page
    that has none. ``params`` names the section and the page."""
    anchor = catalogue.anchor_of(key)
    if anchor is None:
        return []
    params = {"type": anchor.type, "template": page_type_of(key) or ""}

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


def with_anchor(
    key: str, data: dict[str, Any], catalogue: Catalogue
) -> dict[str, Any]:
    """Document *data* of *key* with its page's anchor: *data* itself when it
    holds one or the page has none, else a copy with the anchor of the page's
    default document (``templateDefaults``) after its sections. One that is
    hidden or there twice is left for :func:`anchor_issues` to refuse.

    The anchor keeps the id it has in the default, unless another node of the
    document has taken it: ids are unique across a document."""
    anchor = catalogue.anchor_of(key)
    if anchor is None or sections_of_type(data, anchor.type):
        return data
    default = catalogue.template_defaults[page_type_of(key) or ""]
    ((node_id, node),) = sections_of_type(default, anchor.type)
    taken, free, count = set(_node_ids(data["sections"])), node_id, 1
    while free in taken:
        count += 1
        suffix = f"_{count}"
        free = node_id[: NODE_ID_MAX_LENGTH - len(suffix)] + suffix
    return {
        **data,
        "sections": {**data["sections"], free: copy.deepcopy(node)},
        "order": [*data["order"], free],
    }
