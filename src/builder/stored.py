"""What a stored document holds, read without a catalogue.

A stored document may be older than the blocks the storefront has now, so
nothing here asks what a setting means. :func:`kept_of` is what the document
that replaces it may keep (``builder.validation``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from builder.icons import ICON_PREFIX

VERSIONED_TYPE = re.compile(r"^([^@\s]+)@(\d+)$")


def _versioned_types(data: Any) -> dict[str, re.Match[str]]:
    """``{node id: its type, matched}`` for every node in a stored document,
    at any depth. Tolerant of malformed data: anything that is not a node
    shape is skipped."""
    found: dict[str, re.Match[str]] = {}

    def collect(nodes: Any) -> None:
        if not isinstance(nodes, dict):
            return
        for node_id, node in nodes.items():
            if not isinstance(node_id, str) or not isinstance(node, dict):
                continue
            versioned = node.get("type")
            match = (
                VERSIONED_TYPE.match(versioned)
                if isinstance(versioned, str)
                else None
            )
            if match is not None:
                found[node_id] = match
            collect(node.get("blocks"))

    if isinstance(data, dict):
        collect(data.get("sections"))
    return found


def node_types(data: Any) -> dict[str, str]:
    """``{node id: block type name}`` (without ``@version``) of a stored
    document's nodes."""
    return {
        node_id: match.group(1)
        for node_id, match in _versioned_types(data).items()
    }


def block_types_of(data: Any) -> list[str]:
    """Every ``<type>@<version>`` a stored document holds, sorted: what a
    version records of it (``validation.Validated.block_types``)."""
    return sorted({match.group() for match in _versioned_types(data).values()})


def held_icons(data: Any) -> frozenset[str]:
    """Every icon name in the stored document *data*, whatever setting it is
    in and whatever version its block has: any text that starts like one."""
    found: set[str] = set()
    pending = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and value.startswith(ICON_PREFIX):
            found.add(value)
    return frozenset(found)


@dataclass(frozen=True, slots=True)
class Kept:
    """What a document may go on holding because the stored one holds it:
    a rule that came after it stops no other change to the page. Empty for a
    document that replaces none."""

    #: node id -> its block type name (:func:`node_types`): such a node stays
    #: while its store feature is off or unknown.
    nodes: Mapping[str, str] = field(default_factory=dict)
    #: The icon names it holds (:func:`held_icons`): each stays, wherever
    #: in the page, whether the catalogue has it or not.
    icons: frozenset[str] = frozenset()


def kept_of(data: Any) -> Kept:
    """What the stored document *data* lets the one that replaces it keep."""
    return Kept(nodes=node_types(data), icons=held_icons(data))
