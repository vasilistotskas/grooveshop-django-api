"""Bring the stored documents up to the current version of their blocks.

The storefront upgrades an older node when it reads one, and the editor when
it loads one, but Django accepts only the current version of a block, so a
draft nobody opened since a block moved cannot be published, and a release
written before a block took data settings records no dependency rows for them.
This module writes the same upgrades into what is stored:
``manage.py persist_block_upgrades``. A translation is kept apart from its
node, by setting pointer, so it moves with it: :func:`upgrade_translations`.

How a block gets from one version to the next is written once, in the
storefront: steps that are data, which the catalogue states with the block
(``BlockDefinition.upgrade``). ``builder.upgrade_steps`` runs them, and
``tests/fixtures/builder/upgrade-cases.json``, a pinned copy of the
storefront's cases, holds both sides to the same answers.
"""

from __future__ import annotations

import copy
from collections import Counter
from collections.abc import Iterator
from typing import Any

from builder import pointers
from builder.anchors import AnchorPlaceUnknown, with_anchor
from builder.published import localised
from builder.stored import VERSIONED_TYPE
from builder.storefront import BlockDefinition, Catalogue
from builder.upgrade_steps import NoUpgradePath, run_steps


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
    body = node
    icons = tuple(icon.name for icon in catalogue.icons)
    for version in range(written, current):
        steps = definition.upgrade.get(version)
        if steps is None:
            raise NoUpgradePath(f"no upgrade from {name}@{version}")
        body = run_steps(body, steps, node_id, icons)
    return {**copy.deepcopy(body), "type": f"{name}@{current}"}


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
    current version and its working part in it (``anchors.with_anchor``: a
    page's anchor, or the footer's), and of its overlay *i18n* moved with them; and what moved: how many nodes of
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
