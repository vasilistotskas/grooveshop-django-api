"""The variant groups of a file, which only all of its rows together show.

``#12`` in the ``variant_group`` column is a group of the store. Any other
text ties the rows that have it: to the group their products share already,
else to a new one.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from django.utils.translation import gettext

from product.catalogue import cells
from product.catalogue.cells import Name, Ref, Stored
from product.catalogue.relations import GROUP

TITLES = "variant_group_name"


@dataclass(frozen=True)
class Member:
    """A row that says something of a group, or whose product is in one."""

    number: int
    #: The group of its product now.
    current: int | None
    #: What the cell says; ``None`` when it is empty.
    given: Name | None
    #: Whether the row takes its product out of its group.
    leaves: bool
    #: Language to title, as the row gives them.
    titles: Mapping[str, str]
    #: The attributes the store does not have yet, with the row's values.
    new_attributes: Mapping[str, frozenset[str]]


@dataclass
class Titled:
    """A group the import makes or gives a title."""

    rows: list[int] = field(default_factory=list)
    #: Language to (the title now, the new one, the rows that give it).
    titles: dict[str, tuple[Stored, str, list[int]]] = field(
        default_factory=dict
    )


@dataclass
class Settled:
    """What the rows together mean."""

    #: Row to (the group's cell now, what it should be).
    changes: dict[int, tuple[Stored, Stored]] = field(default_factory=dict)
    #: (rows, column, what is wrong with them).
    problems: list[tuple[list[int], str, str]] = field(default_factory=list)
    #: The group's cell to what is new of it.
    groups: dict[str, Titled] = field(
        default_factory=lambda: defaultdict(Titled)
    )
    #: The new attributes that products of one group differ by.
    variant_attributes: set[str] = field(default_factory=set)


def _cell(group: Name | None) -> Stored:
    return cells.stored(cells.NAME_OR_NUMBER.write(group))


def _refs(ids: Iterable[int]) -> str:
    return ", ".join(str(Ref(pk)) for pk in sorted(ids))


def settle(
    members: list[Member], titles_now: Mapping[int, Mapping[str, str]]
) -> Settled:
    settled = Settled()
    tied: dict[str, list[Member]] = defaultdict(list)
    for member in members:
        if isinstance(member.given, str):
            tied[member.given].append(member)
    target: dict[int, Name | None] = {}
    for name, rows in tied.items():
        shared = {row.current for row in rows if row.current is not None}
        numbers = [row.number for row in rows]
        if len(shared) > 1:
            settled.problems.append(
                (
                    numbers,
                    GROUP,
                    gettext(
                        'The products of "%(name)s" are in different groups '
                        "now: %(groups)s. Write the number of the one they "
                        "should share in each of these rows."
                    )
                    % {"name": name, "groups": _refs(shared)},
                )
            )
            continue
        group = Ref(shared.pop()) if shared else name
        target.update(dict.fromkeys(numbers, group))
        if isinstance(group, str):
            settled.groups[str(_cell(group))].rows = numbers
    for member in members:
        if isinstance(member.given, Ref):
            target[member.number] = member.given
        elif member.given is None and not member.leaves:
            target[member.number] = (
                None if member.current is None else Ref(member.current)
            )
    _settle_membership(settled, members, target)
    _settle_titles(settled, members, target, titles_now)
    return settled


def _settle_membership(
    settled: Settled,
    members: list[Member],
    target: Mapping[int, Name | None],
) -> None:
    differ: dict[tuple[Name, str], set[frozenset[str]]] = defaultdict(set)
    for member in members:
        group = target.get(member.number)
        now = None if member.current is None else Ref(member.current)
        # Without a group and without leaving its own: its name ties products
        # of several, which was said already.
        if group != now and (group is not None or member.leaves):
            settled.changes[member.number] = (_cell(now), _cell(group))
        if group is not None:
            for attribute, values in member.new_attributes.items():
                differ[group, attribute].add(values)
    settled.variant_attributes = {
        attribute
        for (_group, attribute), values in differ.items()
        if len(values) > 1
    }


def _settle_titles(
    settled: Settled,
    members: list[Member],
    target: Mapping[int, Name | None],
    titles_now: Mapping[int, Mapping[str, str]],
) -> None:
    given: dict[tuple[Name, str], dict[str, list[int]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for member in members:
        group = target.get(member.number)
        own = titles_now.get(member.current or 0, {})
        for language, title in member.titles.items():
            if title == own.get(language, ""):
                # As exported, also on a row that goes to another group.
                continue
            if group is not None:
                given[group, language][title].append(member.number)
            elif not isinstance(member.given, str):
                settled.problems.append(
                    (
                        [member.number],
                        f"{TITLES}_{language}",
                        gettext(
                            "The product is in no variant group. Write one in "
                            "the variant_group column too."
                        ),
                    )
                )
    for (group, language), titles in given.items():
        now = titles_now[group.id][language] if isinstance(group, Ref) else None
        titles.pop(now or "", None)
        if len(titles) > 1:
            numbers = sorted(
                number for rows in titles.values() for number in rows
            )
            settled.problems.append(
                (
                    numbers,
                    f"{TITLES}_{language}",
                    gettext(
                        "Rows %(rows)s give the same variant group different "
                        "titles."
                    )
                    % {"rows": ", ".join(map(str, numbers))},
                )
            )
            continue
        for title, rows in titles.items():
            settled.groups[str(_cell(group))].titles[language] = (
                now,
                title,
                rows,
            )
