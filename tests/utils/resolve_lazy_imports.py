"""Import every first-party module, then resolve every lazy import in them.

Run in a process of its own, as production starts: `django.setup()`, then
the modules, then first use. Resolving inside the pytest worker would run
against modules the suite has already loaded, patched and ordered its own
way. It is started by `tests/unit/core/test_lazy_imports_resolve.py`:

    PYTHONPATH=src DJANGO_SETTINGS_MODULE=tests.settings \
        python -m tests.utils.resolve_lazy_imports <root> [<root> ...]

Each `<root>` is a folder that holds top-level packages (`src`). Exit
status 0 when every module imported and every proxy resolved, 1 with one
line per failure otherwise. A run that found no module or no lazy import to
resolve is not a pass either when `--expect-lazy` is given: the check is
then as blind as an empty directory.

`types.LazyImportType.resolve()` imports the module (or the attribute of
it) the proxy stands for, and raises what an access would raise:
`ImportError` for a missing module or name, `ImportCycleError` (a subclass
of it) for a resolution that loops back on itself, `AppRegistryNotReady`
for a model module resolved before the apps are loaded.
https://docs.python.org/3.15/library/types.html#types.LazyImportType
"""

from __future__ import annotations

import argparse
import importlib
import pkgutil
import sys
import types
from pathlib import Path

import django


def module_names(root: Path, failures: list[str]) -> list[str]:
    """Every module of every top-level package under `root`.

    A package that cannot be imported cannot be walked: that is a failure
    (`walk_packages` would swallow an `ImportError` without `onerror`).
    """

    def walk_failed(package: str) -> None:
        failures.append(f"import {package}: {sys.exception()!r}")

    names = []
    for _, name, is_package in pkgutil.iter_modules([str(root)]):
        names.append(name)
        if not is_package:
            continue
        try:
            package = importlib.import_module(name)
        except Exception as error:
            failures.append(f"import {name}: {error!r}")
            continue
        names.extend(
            module.name
            for module in pkgutil.walk_packages(
                package.__path__, prefix=f"{name}.", onerror=walk_failed
            )
        )
    return names


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("roots", nargs="+", type=Path)
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PART",
        help="skip a module with this dotted-name part (`migrations`)",
    )
    parser.add_argument("--expect-lazy", action="store_true")
    options = parser.parse_args(argv)

    django.setup()

    failures: list[str] = []
    imported: list[str] = []
    for root in options.roots:
        for name in module_names(root.resolve(), failures):
            if set(name.split(".")) & set(options.exclude):
                continue
            try:
                importlib.import_module(name)
            except Exception as error:
                failures.append(f"import {name}: {error!r}")
            else:
                imported.append(name)

    resolved = 0
    for name in imported:
        for attribute, value in list(vars(sys.modules[name]).items()):
            if type(value) is not types.LazyImportType:
                continue
            try:
                value.resolve()
            except Exception as error:
                failures.append(f"resolve {name}.{attribute}: {error!r}")
            else:
                resolved += 1

    failures = list(dict.fromkeys(failures))
    sys.stdout.write(
        f"{len(imported)} modules imported, {resolved} lazy imports "
        f"resolved, {len(failures)} failures\n"
    )
    for failure in failures:
        sys.stdout.write(f"{failure}\n")
    if not imported:
        sys.stdout.write("no module was found under the given roots\n")
        return 1
    if options.expect_lazy and not resolved:
        sys.stdout.write("no lazy import was found to resolve\n")
        return 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
