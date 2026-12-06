"""Every lazy import in the source resolves, in a process like production's.

A PEP 810 `lazy import` raises at first use, not at import: a typo, a
module that was renamed or an `ImportCycleError` would sit unseen until
the code path that reads the name runs in production. `ty` reports a
missing module or name statically; it does not see a cycle, and ruff's
TID255 misses a name a `@dataclass` reads when the class is created. So
this test starts a process the way production starts one
(`django.setup()`), imports every first-party module, and resolves every
`types.LazyImportType` it finds in their namespaces
(`tests/utils/resolve_lazy_imports.py`).

It must be a process of its own: resolving inside the pytest worker would
run against modules the suite has already loaded, patched and ordered its
own way.

What to do when it fails: the output names `module.name` and the error.
A missing module or name is a typo or a move the import did not follow; an
`ImportCycleError` means two modules read each other's lazy names while
they import, so one of them is not lazy for its own reasons: import it
eagerly where the dependency points the right way, or break the cycle.

A gap `resolve()` leaves, probed on Python 3.15.2: `lazy import a.b`
without an alias binds `a` and its proxy resolves `a` only, so a missing
`a.b` shows only when `a.b` is read. `lazy import a.b as b` and
`lazy from a import b` resolve `a.b` itself. The second test below holds
the source to the aliased forms.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC = REPO_ROOT / "src"

# Not importable by design, or not code anyone imports:
#   migrations: a migration is loaded by the migration loader in the
#     order of its graph, and its `RunPython` bodies import models of the
#     time they run at; there is no lazy import in one to resolve.
EXCLUDED_NAME_PARTS = ("migrations",)

# A temporary top-level package of the cases below. It is walked as its own
# root, so it is the only thing those runs import.
_PACKAGE = "lazy_probe_package"


def _run(
    *roots: Path, expect_lazy: bool = False
) -> subprocess.CompletedProcess[str]:
    """The resolver, in a process of its own, as production starts one."""
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(SRC), *(str(root) for root in roots)]
        ),
        "DJANGO_SETTINGS_MODULE": "tests.settings",
    }
    arguments = [sys.executable, "-m", "tests.utils.resolve_lazy_imports"]
    for part in EXCLUDED_NAME_PARTS:
        arguments += ["--exclude", part]
    if expect_lazy:
        arguments.append("--expect-lazy")
    arguments += [str(root) for root in roots]
    return subprocess.run(
        arguments,
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )


def _shown(result: subprocess.CompletedProcess[str]) -> str:
    return f"exit {result.returncode}\n{result.stdout}\n{result.stderr}"


def test_every_lazy_import_in_the_source_resolves():
    result = _run(SRC)

    assert result.returncode == 0, _shown(result)
    assert "0 failures" in result.stdout, _shown(result)


def _probe_package(root: Path, init: str) -> None:
    package = root / _PACKAGE
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "present.py").write_text("NAME = 1\n")
    (package / "consumer.py").write_text(init)


@pytest.mark.parametrize(
    "source",
    [
        "lazy import lazy_probe_package.present as present\n",
        "lazy from lazy_probe_package.present import NAME\n",
    ],
    ids=["module", "name"],
)
def test_a_resolvable_lazy_import_passes(tmp_path, source):
    """The control: the same walk passes when every lazy import is good,
    and it did resolve one (so the failures below are not an artefact)."""
    _probe_package(tmp_path, source)

    result = _run(tmp_path, expect_lazy=True)

    assert result.returncode == 0, _shown(result)
    assert "1 lazy imports resolved, 0 failures" in result.stdout, _shown(
        result
    )


@pytest.mark.parametrize(
    ("source", "reported"),
    [
        (
            "lazy import lazy_probe_package.missing as missing\n",
            "resolve lazy_probe_package.consumer.missing: ModuleNotFoundError",
        ),
        (
            "lazy from lazy_probe_package.missing import NAME\n",
            "resolve lazy_probe_package.consumer.NAME: ModuleNotFoundError",
        ),
        (
            "lazy from lazy_probe_package.present import MISSING\n",
            "resolve lazy_probe_package.consumer.MISSING: ImportError",
        ),
    ],
    ids=["missing module", "missing module in from", "missing name"],
)
def test_a_lazy_import_that_cannot_resolve_fails_the_run(
    tmp_path, source, reported
):
    """The proof the guard works: it must fail on what it forbids."""
    _probe_package(tmp_path, source)

    result = _run(tmp_path, expect_lazy=True)

    assert result.returncode == 1, _shown(result)
    assert "1 failures" in result.stdout, _shown(result)
    assert reported in result.stdout, _shown(result)


def test_a_cycle_through_lazy_names_read_at_import_time_fails_the_run(
    tmp_path,
):
    """`lazy` does not remove a cycle that is read while the modules
    import: each module reads the other's lazy name at its top level, so
    the second import loops back into the first, which has not defined its
    name yet. The walk reports the module that cannot import."""
    package = tmp_path / _PACKAGE
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "first.py").write_text(
        "lazy from lazy_probe_package.second import SECOND\nFIRST = SECOND\n"
    )
    (package / "second.py").write_text(
        "lazy from lazy_probe_package.first import FIRST\nSECOND = FIRST\n"
    )

    result = _run(tmp_path)

    assert result.returncode == 1, _shown(result)
    assert "import lazy_probe_package.first: Import" in result.stdout, _shown(
        result
    )


def test_a_root_without_modules_fails_the_run(tmp_path):
    """Fail closed: a walk that found nothing to import proves nothing."""
    result = _run(tmp_path)

    assert result.returncode == 1, _shown(result)
    assert "no module was found" in result.stdout, _shown(result)


def _unaliased_dotted_lazy_imports(tree: ast.AST) -> list[tuple[int, str]]:
    """`lazy import a.b` with no `as`: its proxy resolves `a`, not `a.b`."""
    return [
        (node.lineno, alias.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.Import) and node.is_lazy
        for alias in node.names
        if "." in alias.name and alias.asname is None
    ]


def test_a_dotted_lazy_import_names_what_it_binds():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        offenders += [
            f"{path.relative_to(REPO_ROOT).as_posix()}:{line} lazy import "
            f"{name}"
            for line, name in _unaliased_dotted_lazy_imports(tree)
        ]

    assert not offenders, (
        "A `lazy import a.b` without an alias binds `a`, and resolving it "
        "does not import `a.b`, so a missing `a.b` would show only at its "
        "first use. Write `lazy import a.b as b` or "
        "`lazy from a import b`:\n  " + "\n  ".join(offenders)
    )


def test_the_dotted_lazy_import_detector_flags_only_the_unaliased_form():
    source = (
        "lazy import a.b\n"
        "lazy import a.b as c\n"
        "lazy import a\n"
        "lazy from a import b\n"
        "import a.b\n"
    )

    assert _unaliased_dotted_lazy_imports(ast.parse(source)) == [(1, "a.b")]
