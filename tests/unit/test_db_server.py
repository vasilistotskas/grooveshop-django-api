"""Which database server a run uses (``tests/settings.py``) and what it says
when there is none (``tests/db_server.py``)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.db_server import START_COMMAND

ROOT = Path(__file__).resolve().parents[2]

#: Loads the suite's settings as pytest does, with the ``.env`` named on the
#: command line in place of the checkout's own (CI has none).
READ_SERVER = """
import json, os.path, sys
import dotenv

load, isfile = dotenv.load_dotenv, os.path.isfile
dotenv.load_dotenv = lambda _path: load(sys.argv[1])
os.path.isfile = lambda name: str(name).endswith("/.env") or isfile(name)

from tests.settings import DATABASES

server = DATABASES["default"]
print(json.dumps([server[key] for key in ("HOST", "PORT", "USER", "PASSWORD")]))
"""

DEVELOPMENT_ENV = """
DB_HOST=192.0.2.1
DB_PORT=5432
DB_USER=developer
DB_PASSWORD=development
"""


def _environment(**server: str) -> dict[str, str]:
    """This process's, without the database server its own run was given.

    Under a database name of its own: importing ``tests.settings`` empties the
    upload folder of its name and worker, which is this worker's otherwise.
    """
    own = {
        "DB_HOST",
        "DB_PORT",
        "DB_USER",
        "DB_PASSWORD",
        "PYTEST_XDIST_WORKER",
    }
    kept = {name: v for name, v in os.environ.items() if name not in own}
    return {
        **kept,
        "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT)]),
        "DB_NAME": "db_server_probe",
        **server,
    }


def _server(tmp_path: Path, **server: str) -> list[str]:
    env_file = tmp_path / ".env"
    env_file.write_text(DEVELOPMENT_ENV)
    result = subprocess.run(
        [sys.executable, "-c", READ_SERVER, str(env_file)],
        cwd=ROOT,
        env=_environment(**server),
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return json.loads(result.stdout.splitlines()[-1])


def test_the_env_files_development_server_is_never_used(tmp_path):
    assert _server(tmp_path) == ["127.0.0.1", "5433", "postgres", "postgres"]


def test_a_server_named_for_the_run_wins(tmp_path):
    """As CI names its own."""
    assert _server(tmp_path, DB_HOST="localhost", DB_PORT="5999") == [
        "localhost",
        "5999",
        "postgres",
        "postgres",
    ]


@pytest.fixture
def closed_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return str(probe.getsockname()[1])


@pytest.mark.parametrize("lane", ["tests/unit/test_db_server.py", "tests_mt"])
def test_a_run_without_its_server_ends_with_the_command_that_starts_it(
    lane, closed_port
):
    result = subprocess.run(
        [sys.executable, "-m", "pytest", lane, "-n", "2"],
        cwd=ROOT,
        env=_environment(DB_HOST="127.0.0.1", DB_PORT=closed_port),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert (
        f"does not answer at 127.0.0.1:{closed_port}: connection failed"
        in result.stderr
    )
    assert f"Start it with: {START_COMMAND}\n" in result.stderr
    # One answer, before any worker or test.
    assert result.stderr.count("Start it with") == 1
    assert "passed" not in result.stdout


def test_the_command_starts_a_service_that_listens_where_the_tests_look():
    compose = yaml.safe_load((ROOT / "infra.compose.yml").read_text())
    development, tests = (
        compose["services"][name] for name in ("db", "test_db")
    )

    assert START_COMMAND.endswith(" test_db")
    assert tests["ports"] == ["127.0.0.1:5433:5432"]
    assert tests["image"] == development["image"]
    assert "volumes" not in tests
