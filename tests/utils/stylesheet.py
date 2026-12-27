"""The project's stylesheet, for the tests that read it.

Built for the run, by the command that builds the image's (``package.json``)
but into a folder of its own: the one in ``src/static/`` may be older than the
templates, or be written by another worker meanwhile.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from django.conf import settings

NODE_MODULES = settings.BASE_DIR / "node_modules"


def npm_package_file(name: str) -> Path:
    path = NODE_MODULES / name
    if not path.exists():
        raise RuntimeError(f"{path} is missing: run `npm ci`.")
    return path


@pytest.fixture(scope="session")
def built_stylesheet(tmp_path_factory: pytest.TempPathFactory) -> Path:
    npm_package_file(".bin/tailwindcss")
    built = tmp_path_factory.mktemp("css") / "styles.css"
    subprocess.run(
        ["npm", "run", "--silent", "stylesheet", "--", "--output", built],
        check=True,
        cwd=settings.BASE_DIR,
        timeout=60,
    )
    return built
