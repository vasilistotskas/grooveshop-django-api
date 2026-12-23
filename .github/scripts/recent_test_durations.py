"""Write the test durations the CI shards split from.

pytest-split cuts the suite into shards of equal time, so it needs each
test's time on a CI runner. Every CI run whose shards all passed stores
what it measured as the ``test-durations`` artifact
(``merge_test_durations.py``). This script takes the newest of them and
writes each test's median, in the ``Test durations`` job of ``ci.yml``::

    python .github/scripts/recent_test_durations.py --output durations.json

The times used to live in a committed ``.test_durations`` that a person
had to refresh. Nobody did after 2026-11-11, and by 2026-12-23 it knew 60%
of the tests. Nothing has to be refreshed now, and no bot commits to
``main``.

The median of several runs, not the newest run: a hosted runner is up to
twice as fast as another, so one run's times say as much about its four
or five machines as about the tests (measured on 40 runs, docs/ci.md).

Only artifacts of this repository's own branches count: a pull request
from a fork runs its own copy of the workflow and could upload anything.

Stdlib only, plus the ``gh`` CLI (``GH_TOKEN`` with actions read) and
the runner's ``GITHUB_REPOSITORY``.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import statistics
import subprocess
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

ARTIFACT = "test-durations"
ARTIFACT_FILE = "test-durations.json"
RUNS = 9


def newest_usable(artifacts: list[dict], count: int) -> list[int]:
    """The ids of the ``count`` newest artifacts a split may rely on."""
    usable = [
        artifact
        for artifact in artifacts
        if not artifact["expired"]
        and artifact["workflow_run"]["head_repository_id"]
        == artifact["workflow_run"]["repository_id"]
    ]
    usable.sort(key=lambda artifact: artifact["created_at"], reverse=True)
    return [artifact["id"] for artifact in usable[:count]]


def median_durations(runs: list[dict[str, float]]) -> dict[str, float]:
    """Each test's median over the runs that ran it."""
    times: defaultdict[str, list[float]] = defaultdict(list)
    for run in runs:
        for test, duration in run.items():
            times[test].append(duration)
    return {test: statistics.median(times[test]) for test in sorted(times)}


def _gh_api(path: str) -> bytes:
    repository = os.environ["GITHUB_REPOSITORY"]
    return subprocess.run(
        ["gh", "api", f"repos/{repository}/{path}"],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout


def _download(artifact_id: int) -> dict[str, float]:
    archive = _gh_api(f"actions/artifacts/{artifact_id}/zip")
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        return json.loads(files.read(ARTIFACT_FILE))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    listing = json.loads(
        _gh_api(f"actions/artifacts?name={ARTIFACT}&per_page=100")
    )
    ids = newest_usable(listing["artifacts"], RUNS)
    if not ids:
        # pytest-split then gives every test the same weight.
        print(
            "::warning::No recent CI run stored test durations, so the shards"
            " get equal numbers of tests, not equal time. See docs/ci.md."
        )
    durations = median_durations([_download(id_) for id_ in ids])
    args.output.write_text(json.dumps(durations), encoding="utf-8")
    print(f"{len(durations)} tests, median of {len(ids)} runs: {ids}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
