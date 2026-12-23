"""What the CI shards are split from: the median of the newest CI runs.

A wrong answer fails quietly, as shards that drift toward their timeout,
and two shards that split from different times would run a test twice or
not at all. The workflow half is checked in ``ci.yml`` itself.
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import zipfile
from pathlib import Path

import pytest
import yaml

_GITHUB = Path(__file__).resolve().parents[3] / ".github"
_SCRIPT = _GITHUB / "scripts" / "recent_test_durations.py"
_spec = importlib.util.spec_from_file_location("recent_test_durations", _SCRIPT)
assert _spec is not None and _spec.loader is not None
recent_test_durations = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(recent_test_durations)

_JOBS = yaml.safe_load(
    (_GITHUB / "workflows" / "ci.yml").read_text(encoding="utf-8")
)["jobs"]


def _artifact(id_: int, created_at: str, *, fork=False, expired=False) -> dict:
    return {
        "id": id_,
        "created_at": created_at,
        "expired": expired,
        "workflow_run": {
            "repository_id": 1,
            "head_repository_id": 2 if fork else 1,
        },
    }


def test_the_newest_artifacts_are_taken_whatever_order_they_are_listed_in():
    artifacts = [
        _artifact(1, "2026-12-01T00:00:00Z"),
        _artifact(3, "2026-12-03T00:00:00Z"),
        _artifact(2, "2026-12-02T00:00:00Z"),
    ]

    assert recent_test_durations.newest_usable(artifacts, 2) == [3, 2]


def test_a_fork_or_an_expired_artifact_is_never_taken():
    artifacts = [
        _artifact(1, "2026-12-01T00:00:00Z"),
        _artifact(2, "2026-12-02T00:00:00Z", expired=True),
        _artifact(3, "2026-12-03T00:00:00Z", fork=True),
    ]

    assert recent_test_durations.newest_usable(artifacts, 2) == [1]


def test_each_test_gets_its_median_over_the_runs_that_ran_it():
    runs = [
        {"tests/a.py::t": 1.0, "tests/b.py::t": 4.0},
        {"tests/a.py::t": 9.0},
        {"tests/a.py::t": 2.0, "tests/new.py::t": 5.0},
    ]

    assert recent_test_durations.median_durations(runs) == {
        "tests/a.py::t": 2.0,
        "tests/b.py::t": 4.0,
        "tests/new.py::t": 5.0,
    }


def _zip(durations: dict[str, float]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("test-durations.json", json.dumps(durations))
    return buffer.getvalue()


def _run_main(monkeypatch, tmp_path, answers: dict[str, bytes]) -> dict:
    output = tmp_path / "durations.json"
    monkeypatch.setattr(recent_test_durations, "_gh_api", answers.__getitem__)
    monkeypatch.setattr("sys.argv", ["script", "--output", str(output)])
    assert recent_test_durations.main() == 0
    return json.loads(output.read_text(encoding="utf-8"))


_LISTING = "actions/artifacts?name=test-durations&per_page=100"


def test_the_artifacts_are_downloaded_and_written(monkeypatch, tmp_path):
    listing = {
        "artifacts": [
            _artifact(7, "2026-12-02T00:00:00Z"),
            _artifact(6, "2026-12-01T00:00:00Z"),
        ]
    }

    written = _run_main(
        monkeypatch,
        tmp_path,
        {
            _LISTING: json.dumps(listing).encode(),
            "actions/artifacts/7/zip": _zip({"tests/a.py::t": 1.0}),
            "actions/artifacts/6/zip": _zip({"tests/a.py::t": 2.0}),
        },
    )

    assert written == {"tests/a.py::t": 1.5}


def test_no_artifact_at_all_warns_and_weighs_every_test_the_same(
    monkeypatch, tmp_path, capsys
):
    written = _run_main(monkeypatch, tmp_path, {_LISTING: b'{"artifacts": []}'})

    assert written == {}
    assert capsys.readouterr().out.startswith("::warning::No recent CI run")


def _step(job: str, name: str) -> dict:
    (step,) = (s for s in _JOBS[job]["steps"] if s.get("name") == name)
    return step


def test_every_shard_splits_from_the_one_file_of_its_run():
    upload = _step("test-durations", "Upload them for the shards")["with"]
    download = _step("testing", "Download the durations to split from")["with"]
    shard = _step("testing", "Run Tests (shard)")["run"]

    assert "test-durations" in _JOBS["testing"]["needs"]
    assert download == {"name": upload["name"]}
    assert shard.startswith(f"cp {upload['path']} test-durations-shard-")


def test_the_shard_count_is_the_same_everywhere():
    groups = _JOBS["testing"]["strategy"]["matrix"]["group"]
    shard = _step("testing", "Run Tests (shard)")["run"]
    merged = re.findall(
        r"--shards (\d+)", _step("coverage", "Merge shard durations")["run"]
    )

    assert groups == list(range(1, len(groups) + 1))
    assert "--splits ${{ strategy.job-total }} " in shard
    assert merged == [str(len(groups))]


@pytest.mark.parametrize("job", ["test-durations", "testing"])
def test_the_durations_job_may_only_read(job):
    permissions = _JOBS[job].get("permissions", {})

    assert set(permissions.values()) <= {"read"}


def test_later_runs_find_what_this_run_measured():
    upload = _step("coverage", "Upload merged durations")["with"]

    assert upload["name"] == recent_test_durations.ARTIFACT
    assert upload["path"] == recent_test_durations.ARTIFACT_FILE
