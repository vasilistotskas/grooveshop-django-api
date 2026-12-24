"""What a rejected-shipment alert says in our words reaches each reader in
their language.

Every caller of ``alert_admins_shipment_creation_failed`` passes its remedy,
and any account of its own in ``error``, as a lazy translation: a plain or an
f-string would reach a Greek store in English. A carrier's own message
(``str(exc)``) stays as the carrier wrote it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from django.conf import settings

ALERT = "alert_admins_shipment_creation_failed"


def _calls() -> list[tuple[str, ast.Call]]:
    found = []
    for path in sorted(Path(settings.SRC_DIR).rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found += [
            (f"{path.relative_to(settings.SRC_DIR)}:{node.lineno}", node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", ""))
            == ALERT
        ]
    return found


CALLS = _calls()


def test_the_callers_are_found():
    assert len(CALLS) >= 10


@pytest.mark.parametrize(
    "call", [call for _where, call in CALLS], ids=[w for w, _ in CALLS]
)
def test_our_sentences_are_translatable(call):
    for keyword in call.keywords:
        if keyword.arg in {"error", "remedy"}:
            assert not isinstance(keyword.value, (ast.Constant, ast.JoinedStr))
