"""A mock left in a first-party module fails the test that left it.

A patch is meant to end with the test. One that does not (a patcher
started and never stopped, a module attribute assigned a mock by hand)
leaves the mock in the module for every later test in the process, and
whether a later test notices depends on which tests ran before it on that
worker. The fix is never in the later test.

PEP 810 `lazy from x import Name` makes the same leak easy to cause from
a correct-looking patch: a consumer whose first use of `Name` happens
inside `mock.patch("x.Name")` resolves the proxy to the mock and keeps it
(docs/testing.md, "Patching").

The scan reads `vars(module)`, which returns a lazy-import proxy without
resolving it (https://docs.python.org/3.15/library/types.html,
`types.LazyImportType`), and it looks at `type(value)`, never at
`value.__class__`: `isinstance` falls back to `__class__` when the type
does not match, and that attribute on a `LazyObject` or a proxy runs its
setup. A test lane imports the hook and the first-party packages come from
`[tool.importlinter] root_packages`, the one list of them.

The hook runs after the test's fixtures are torn down, not as a fixture:
a fixture's teardown order follows the order the autouse fixtures were
set up in, and a patcher a fixture stops in its own teardown would be
reported by a check that ran before it.
"""

from __future__ import annotations

import sys
import tomllib
from functools import cache
from pathlib import Path
from types import ModuleType
from unittest.mock import NonCallableMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# Each mock already reported, so that the test that left it is the one
# that fails and the rest of the process is not failed one by one.
_reported: set[tuple[str, str, int]] = set()


@cache
def first_party_packages() -> frozenset[str]:
    """The top-level packages of this repository, as import-linter has them."""
    config = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    return frozenset(config["tool"]["importlinter"]["root_packages"])


def mocks_in_first_party_modules() -> list[tuple[str, str, int]]:
    """`(module, attribute, id)` of every mock held by a first-party module.

    `Mock`, `MagicMock`, `AsyncMock`, `NonCallableMagicMock` and
    `PropertyMock` are all subclasses of `NonCallableMock`. A function
    returned by `create_autospec(function)` is not one, so a leaked autospec
    of a plain function is not seen.
    """
    packages = first_party_packages()
    found = []
    for name, module in list(sys.modules.items()):
        if not isinstance(module, ModuleType):
            continue
        if name.partition(".")[0] not in packages:
            continue
        for attribute, value in list(vars(module).items()):
            if issubclass(type(value), NonCallableMock):
                found.append((name, attribute, id(value)))
    return found


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Fail the test when it leaves a mock in a first-party module."""
    result = yield
    leaked = [
        leak for leak in mocks_in_first_party_modules() if leak not in _reported
    ]
    if leaked:
        _reported.update(leaked)
        names = "\n  ".join(f"{module}.{name}" for module, name, _ in leaked)
        pytest.fail(
            "This test left a mock in a first-party module (a patcher that "
            "was started and never stopped, or an attribute assigned a "
            "mock). Patch with `mock.patch` as a context manager or "
            "decorator, `monkeypatch.setattr`, or stop the patcher in a "
            "finalizer (docs/testing.md, 'Patching'):\n  " + names,
            pytrace=False,
        )
    return result
