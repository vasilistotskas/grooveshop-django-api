"""What must hold of a sortable model's rows once every writer is done."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from mptt.models import MPTTModel

from core.models import SortableModel


def places(model: type[SortableModel], *scope: str) -> dict[Any, list[int]]:
    """The positions of the rows of *model*, lowest first, for each value of
    the fields *scope*."""
    found: dict[Any, list[int]] = defaultdict(list)
    for *of, place in (
        model._base_manager.order_by("sort_order")
        .values_list(*scope, "sort_order")
        .iterator()
    ):
        found[tuple(of)].append(place)
    return dict(found)


def assert_no_gap(model: type[SortableModel], *scope: str) -> None:
    """Every ordering counts 0, 1, 2 with none missing and none twice."""
    found = places(model, *scope)
    assert found == {of: list(range(len(each))) for of, each in found.items()}


def assert_tree_is_whole(model: type[MPTTModel]) -> None:
    """The tree columns of every row say what the parents say: each tree is
    numbered without a gap, children in their order."""
    rows = list(
        model._base_manager.order_by("sort_order").values_list(
            "pk", "parent_id", "tree_id", "level", "lft", "rght"
        )
    )
    children: dict[int | None, list[int]] = defaultdict(list)
    for pk, parent, *_ in rows:
        children[parent].append(pk)
    stored = {pk: tuple(tree) for pk, _parent, *tree in rows}
    wanted: dict[int, tuple[int, ...]] = {}

    def number(pk: int, tree_id: int, level: int, left: int) -> int:
        right = left + 1
        for child in children[pk]:
            right = number(child, tree_id, level + 1, right)
        wanted[pk] = (tree_id, level, left, right)
        return right + 1

    for root in children[None]:
        number(root, stored[root][0], 0, 1)
    assert stored == wanted
    trees = [stored[root][0] for root in children[None]]
    assert len(set(trees)) == len(trees)
