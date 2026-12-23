"""Merge the durations each CI shard recorded into one file per run.

Each shard stores the durations of the tests it ran, measured on the
runner under the suite's coverage and xdist load, and uploads them as the
``test-durations-shard-<n>`` artifact. The Coverage Gate job downloads
them and merges them with this script::

    python .github/scripts/merge_test_durations.py --from-dir <directory> \\
        --shards <count> --output test-durations.json

The result is the run's ``test-durations`` artifact, which the next runs
split from (``recent_test_durations.py``). Every shard must be present: a
partial merge would silently drop part of the suite back to the average
weight, which is what unbalances the shards.

Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ARTIFACT_PREFIX = "test-durations-shard-"


def merge(shards: dict[int, dict[str, float]], expected: int) -> dict:
    """One duration per test, from exactly the shards ``1..expected``.

    Raises ``ValueError`` when a shard is missing or two shards both
    claim a test — pytest-split never runs a test in two groups, so an
    overlap means the files do not come from the same split.
    """
    missing = sorted(set(range(1, expected + 1)) - set(shards))
    if missing:
        raise ValueError(f"missing shard(s): {missing}")

    merged: dict[str, float] = {}
    for group in sorted(shards):
        for test, duration in shards[group].items():
            if test in merged:
                raise ValueError(f"{test} was recorded by two shards")
            merged[test] = duration
    return dict(sorted(merged.items()))


def read_shards(into: Path) -> dict[int, dict[str, float]]:
    """The shard files under ``into``, one directory per artifact."""
    shards: dict[int, dict[str, float]] = {}
    for directory in into.glob(f"{ARTIFACT_PREFIX}*"):
        group = int(directory.name.removeprefix(ARTIFACT_PREFIX))
        (file,) = directory.iterdir()
        shards[group] = json.loads(file.read_text(encoding="utf-8"))
    return shards


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--from-dir", type=Path, required=True)
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    shards = read_shards(args.from_dir)
    try:
        merged = merge(shards, args.shards)
    except ValueError as exc:
        print(f"{args.from_dir}: {exc}", file=sys.stderr)
        return 1

    args.output.write_text(json.dumps(merged), encoding="utf-8")
    for group in sorted(shards):
        total = sum(shards[group].values()) / 60
        print(f"shard {group}: {len(shards[group])} tests, {total:.1f} min")
    print(f"wrote {len(merged)} tests to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
