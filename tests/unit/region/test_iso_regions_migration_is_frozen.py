"""``region.0014`` must do on every database what it did on the first one,
however the app's Greek regions change later: it reads its own frozen copy
of the data and nothing of the app's."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).parents[3] / "src" / "region" / "migrations"
FROZEN_DATA = "region.migrations._iso_greek_regions_data"
#: Where the app's current regions and models live.
APP_MODULES = ("region.data", "region.models")


def _imports(path: Path) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    return imported


@pytest.mark.parametrize(
    "name", ["0014_iso_greek_regions.py", "_iso_greek_regions_data.py"]
)
def test_it_imports_nothing_of_the_apps_regions(name):
    app_imports = {
        module
        for module in _imports(MIGRATIONS / name)
        if module.startswith(APP_MODULES)
    }

    assert app_imports == set()


def test_it_reads_the_frozen_copy():
    assert FROZEN_DATA in _imports(MIGRATIONS / "0014_iso_greek_regions.py")
