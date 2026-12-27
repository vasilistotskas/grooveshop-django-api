"""What must hold of a tree's rows once every writer is done."""

from __future__ import annotations

from collections import defaultdict

from core.models import TreeModel


def assert_tree_is_whole(model: type[TreeModel]) -> None:
    """The tree columns of every row say what the parents say: each tree is
    numbered without a gap, children in their order."""
    children: dict[int | None, list[int]] = defaultdict(list)
    stored: dict[int, tuple[int, ...]] = {}
    for pk, parent, *tree in model._base_manager.order_by(
        *model._mptt_meta.order_insertion_by, "pk"
    ).values_list("pk", "parent_id", "tree_id", "level", "lft", "rght"):
        children[parent].append(pk)
        stored[pk] = tuple(tree)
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
    assert trees == sorted(set(trees))
