"""Start-up discovery finds every registration, without help from the tests.

Django's admin imports ``<app>.admin``, Celery imports ``<app>.tasks``, and
the email catalogue imports ``<app>.emails``; none of them walks a package's
submodules. A package of that name imports its submodules for their
registration (``src/order/admin/__init__.py``, ``src/order/tasks/__init__.py``). A
submodule left out of that import is invisible to a worker, beat or the
admin, yet every in-process test still sees it: the test that imports it
registers it before the guards look (django#976 measured it: the task-name
lock passes with ``order.tasks.periodic`` dropped once a test imports it).

So this runs a fresh process: Django set up and Celery's discovery done, as
a server or a worker starts, then every module of ``src/`` imported. A
registration the import adds is one the start-up missed. A late email
declaration fails at its import (the registry is frozen), which is reported
the same way.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SOURCE = REPO_ROOT / "src"

_PROBE = """
import importlib, json, sys
from pathlib import Path

import django

django.setup()

from django.contrib import admin

from admin.platform_site import platform_admin_site
from core import celery_app

celery_app.autodiscover_tasks(force=True)


def snapshot():
    return {
        "admin": {m._meta.label for m in admin.site._registry},
        "platform admin": {m._meta.label for m in platform_admin_site._registry},
        "celery": set(celery_app.tasks),
    }


before = snapshot()
source = Path(sys.argv[1])
failed = {}
for path in sorted(source.rglob("*.py")):
    parts = path.relative_to(source).with_suffix("").parts
    if "migrations" in parts or parts[0] in {"asgi", "settings"}:
        continue
    name = ".".join(part for part in parts if part != "__init__")
    try:
        importlib.import_module(name)
    except Exception as error:
        failed[name] = f"{type(error).__name__}: {error}"
after = snapshot()
print(json.dumps({
    "late": {key: sorted(after[key] - before[key]) for key in before},
    "failed": failed,
}))
"""


def _probe() -> dict:
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(SOURCE), str(REPO_ROOT)]),
    }
    completed = subprocess.run(
        [sys.executable, "-c", _PROBE, str(SOURCE)],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
        check=False,
        timeout=300,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_start_up_discovery_misses_nothing():
    report = _probe()
    late = {kind: names for kind, names in report["late"].items() if names}
    assert not late, (
        "Registered only once the module was imported: add it to its "
        f"package's __init__ import: {late}"
    )
    assert not report["failed"], (
        f"These modules fail to import after start-up: {report['failed']}"
    )
