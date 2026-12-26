"""The icon names a block's setting may hold: the catalogue's ``iconSets``.

An icon setting's schema says ``format: "builder-icon"``, and the names that
exist are listed once, by set: ``{"lucide": ["zap", ...]}`` is
``i-lucide-zap``. The list holds the older and the retired names of a set as
well, so no name a page took from it is lost to an update.
:func:`format_checker` gives every validator of a catalogue the check, and
``builder.validation`` makes a problem of what it refuses.

A blog category's icon is another rule, over the catalogue's shorter ``icons``
(``blog.icons``).
"""

from __future__ import annotations

import heapq
import json
from collections import Counter, defaultdict
from collections.abc import Mapping
from typing import Any

from django.utils.translation import gettext as _
from jsonschema import Draft202012Validator, FormatChecker

#: The JSON Schema ``format`` of an icon setting (the storefront's
#: ``BUILDER_ICON_FORMAT``).
ICON_FORMAT = "builder-icon"

#: What every icon name starts with, in any set.
ICON_PREFIX = "i-"

#: How many names a refusal suggests.
NEAR_NAMES = 5


class UnknownIcon(ValueError):
    """An icon setting names an icon no set has. The schema error that
    refuses the setting holds it as its ``cause``."""

    def __init__(self, name: str, by_word: Mapping[str, list[str]]) -> None:
        super().__init__(name)
        self.name = name
        self._by_word = by_word

    def near(self) -> list[str]:
        """The names that share the most words with this one, the shortest
        first: what an AI app that made the name up most likely meant."""
        shared = Counter(
            candidate
            for word in _words(self.name.strip())
            for candidate in self._by_word.get(word, ())
        )
        return heapq.nsmallest(
            NEAR_NAMES,
            shared,
            key=lambda each: (-shared[each], each.count("-"), each),
        )

    def message(self) -> str:
        """The name is written as JSON, so a line break after it shows."""
        name = json.dumps(self.name)
        if near := self.near():
            return _(
                "There is no icon called %(icon)s. Close names: %(near)s."
            ) % {"icon": name, "near": ", ".join(near)}
        return _("There is no icon called %(icon)s.") % {"icon": name}


def _words(name: str) -> set[str]:
    """The words of an icon name after ``i-<set>``, less the numbers: names
    that end in ``-2`` have nothing else in common. ``fa6-solid`` leaves its
    ``solid`` behind, a word of that whole set."""
    return {word for word in name.split("-")[2:] if not word.isdigit()}


def _names(icon_sets: Any) -> frozenset[str]:
    """Every name of ``iconSets`` as a store saves it. One of another shape is
    a catalogue bug, refused when the catalogue is read."""
    for icon_set, members in icon_sets.items():
        if not (
            isinstance(members, list)
            and all(isinstance(member, str) and member for member in members)
        ):
            raise ValueError(f"the icon set {icon_set} must list its names")
    return frozenset(
        f"{ICON_PREFIX}{icon_set}-{member}"
        for icon_set, members in icon_sets.items()
        for member in members
    )


def format_checker(icon_sets: Any) -> FormatChecker:
    """The formats a catalogue's validators check: the draft's own and, when
    the catalogue lists the names (*icon_sets*, its ``iconSets``, else
    ``None``), :data:`ICON_FORMAT`. A name is matched whole, so
    ``i-lucide-zap`` with a line break after it is refused, which the schema's
    ``pattern`` lets through (Python's ``$``)."""
    checker = FormatChecker(Draft202012Validator.FORMAT_CHECKER.checkers)
    if icon_sets is None:
        return checker
    names = _names(icon_sets)
    by_word: defaultdict[str, list[str]] = defaultdict(list)
    for name in names:
        for word in _words(name):
            by_word[word].append(name)

    @checker.checks(ICON_FORMAT, raises=UnknownIcon)
    def exists(value: object) -> bool:
        if isinstance(value, str) and value not in names:
            raise UnknownIcon(value, by_word)
        return True

    return checker
