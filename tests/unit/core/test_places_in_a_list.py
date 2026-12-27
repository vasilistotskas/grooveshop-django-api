"""Whoever orders by ``sort_order`` lets the key settle a tie.

A deletion leaves a gap among the places and two rows can share one
(``core.models.SortableModel``), so an order by the place alone is whatever
the database's plan makes of a tie: another one in the shop than in the admin.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest
from django.apps import apps
from django.conf import settings

from core.models import SortableModel

SORTABLE = [
    model for model in apps.get_models() if issubclass(model, SortableModel)
]


def _orders(tree: ast.AST) -> Iterator[tuple[int, list[str]]]:
    """Each ``ordering = [...]`` and ``order_by(...)`` with its line."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "ordering"
            for target in node.targets
        ):
            terms = getattr(node.value, "elts", [])
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "order_by"
        ):
            terms = node.args
        else:
            continue
        yield (
            node.lineno,
            [
                str(term.value)
                for term in terms
                if isinstance(term, ast.Constant)
            ],
        )


def test_every_order_by_the_place_ends_with_the_key():
    """In a view the filter backend adds it to every order
    (``CamelCaseOrderingFilter``), so nothing else may follow there."""
    source = Path(settings.SRC_DIR)
    found, wrong = 0, []
    for path in sorted(source.rglob("*.py")):
        if "migrations" in path.parts:
            continue
        in_a_view = "views" in (path.parent.name, path.stem)
        for line, terms in _orders(ast.parse(path.read_text("utf-8"))):
            places = [
                i
                for i, term in enumerate(terms)
                if term.lstrip("-").split("__")[-1] == "sort_order"
            ]
            for i in places:
                found += 1
                rest = [term.lstrip("-") for term in terms[i + 1 :]]
                if rest not in (["pk"], ["id"]) and not (
                    in_a_view and rest == []
                ):
                    wrong.append(f"{path.relative_to(source)}:{line} {terms}")
    assert wrong == []
    assert found > len(SORTABLE)


@pytest.mark.parametrize("model", SORTABLE, ids=lambda m: m._meta.label)
def test_a_model_s_own_order_is_total(model):
    assert model._default_manager.all().totally_ordered
