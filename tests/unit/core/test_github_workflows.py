"""Gates in the GitHub workflows that must fail closed.

``docker.yml`` pushes the image every deploy pins, ``ci.yml``'s release
job releases every run in turn, and ``api-contract.yml`` /
``api-contract-check.yml`` hold pull requests to the API contract, and
``coverage-badge.yml`` never lets an older commit's badge replace a newer
one's. Each check here fails when the guarded line is reverted.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))


_DOCKER = _load("docker.yml")
_STEPS = _DOCKER["jobs"]["push_to_registries"]["steps"]


def _step(name_part: str) -> dict[str, Any]:
    (step,) = (s for s in _STEPS if name_part in s.get("name", ""))
    return step


def _validate(tag: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [shutil.which("bash") or "bash", "-c", _step("Refuse")["run"]],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ["PATH"], "IMAGE_TAG": tag},
    )


@pytest.mark.parametrize(
    "tag", ["v3.311.0-mt.1", "v1.2.3-rc1", "v10.0.12-branch.build.7"]
)
def test_a_pre_release_tag_may_be_dispatched(tag):
    assert _validate(tag).returncode == 0


@pytest.mark.parametrize(
    "tag",
    [
        "v3.311.0",
        "3.311.0-mt.1",
        "v3.311-mt.1",
        "v3.311.0-",
        "v3.311.0-MT.1",
        "v3.311.0-mt 1",
        "v3.311.0-mt.1\nv3.311.0",
        "latest",
        "",
    ],
)
def test_a_tag_that_could_overwrite_a_release_is_refused(tag):
    result = _validate(tag)

    assert result.returncode == 1
    assert result.stdout.startswith(
        "::error::image_tag must be a pre-release tag"
    )


def test_the_tag_is_checked_before_any_login_or_push():
    names = [step.get("name", "") for step in _STEPS]

    assert names[0].startswith("Refuse")
    assert _step("Refuse")["if"] == "github.event_name == 'workflow_dispatch'"
    # The tag reaches the shell through the environment, never the script.
    assert _step("Refuse")["env"] == {"IMAGE_TAG": "${{ inputs.image_tag }}"}


def test_a_dispatch_never_tags_the_ref_it_runs_on():
    """``type=ref,event=tag`` also matches a dispatch run on a tag ref."""
    tags = _step("Extract metadata")["with"]["tags"].splitlines()

    assert tags == [
        "type=ref,event=tag,enable=${{ github.event_name == 'release' }}",
        (
            "type=raw,value=${{ inputs.image_tag }},"
            "enable=${{ github.event_name == 'workflow_dispatch' }}"
        ),
    ]


def test_the_contract_check_of_a_pull_request_has_its_own_concurrency_group():
    """Two fork pull requests from branches of one name must not cancel."""
    group = _load("api-contract.yml")["concurrency"]["group"]

    assert (
        group
        == "${{ github.workflow }}-pr-${{ github.event.pull_request.number }}"
    )
    assert "head_ref" not in group


def test_the_contract_tooling_of_a_pull_request_has_its_own_group():
    """Its pull request runs are grouped by number, a dispatch by its ref."""
    group = _load("api-contract-tests.yml")["concurrency"]["group"]

    assert group == (
        "${{ github.workflow }}-${{ github.event_name == 'pull_request'"
        " && format('pr-{0}', github.event.pull_request.number)"
        " || github.ref }}"
    )
    assert "head_ref" not in group


def test_the_oasdiff_image_comes_from_the_rules_it_runs():
    """The deploy gate reads it from the release's own directory."""
    script = "".join(
        step.get("run", "")
        for step in _load("api-contract-check.yml")["jobs"]["check"]["steps"]
    )

    assert '"$rules/oasdiff-image.txt"' in script
    assert ".api-contract-tooling/api-contract/oasdiff-image.txt" not in script


def test_every_waiting_release_job_keeps_its_turn():
    """A waiting release is never cancelled by another run's release.

    With the default queue of one, the release job of an older run that
    finished its tests later cancels a newer run's waiting release.
    """
    concurrency = _load("ci.yml")["jobs"]["release"]["concurrency"]

    assert concurrency == {"group": "release", "queue": "max"}


_BADGE_STEPS = _load("coverage-badge.yml")["jobs"]["badge"]["steps"]
_PUBLISH_BADGE = next(
    s["run"]
    for s in _BADGE_STEPS
    if s.get("name") == "Publish it on the badges branch"
)
_SHA_A, _SHA_B, _SHA_C = ("a" * 40, "b" * 40, "c" * 40)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def badge_repo(tmp_path):
    """A clone whose origin's ``badges`` branch shows 80%, drawn for A."""
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--quiet", "--bare", str(origin)], check=True
    )
    seed = tmp_path / "seed"
    subprocess.run(
        ["git", "clone", "--quiet", str(origin), str(seed)],
        check=True,
        capture_output=True,
    )
    _git(seed, "switch", "--quiet", "--orphan", "badges")
    (seed / "coverage.svg").write_text("80%", encoding="utf-8")
    _git(seed, "add", "coverage.svg")
    _git(
        seed,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "--quiet",
        "-m",
        f"Coverage of {_SHA_A}",
    )
    _git(seed, "push", "--quiet", "origin", "badges")
    work = tmp_path / "work"
    subprocess.run(
        ["git", "clone", "--quiet", str(origin), str(work)],
        check=True,
        capture_output=True,
    )
    return origin, work, tmp_path


def _publish_badge(
    repo, sha: str, figure: str, newer: tuple[str, ...] = ()
) -> None:
    """Run the publish step for ``sha`` measuring ``figure``. ``gh`` answers
    GitHub's compare of the commit the badge names with ``sha``: behind when
    the badge names one of ``newer``, ahead otherwise."""
    _, work, tmp_path = repo
    runner_temp = tmp_path / f"runner-{sha[0]}"
    runner_temp.mkdir()
    (runner_temp / "coverage.svg").write_text(figure, encoding="utf-8")
    bin_dir = tmp_path / f"bin-{sha[0]}"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    cases = "".join(f'  *"/compare/{n}..."*) echo behind ;;\n' for n in newer)
    gh.write_text(
        f'#!/bin/sh\ncase "$2" in\n{cases}  *) echo ahead ;;\nesac\n',
        encoding="utf-8",
    )
    gh.chmod(0o755)
    subprocess.run(
        [shutil.which("bash") or "bash", "-c", _PUBLISH_BADGE],
        cwd=work,
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "GITHUB_SHA": sha,
            "GITHUB_REPOSITORY": "owner/repo",
            "RUNNER_TEMP": str(runner_temp),
        },
    )


def test_a_newer_run_with_the_same_figure_records_the_commit_it_measured(
    badge_repo,
):
    origin = badge_repo[0]

    _publish_badge(badge_repo, _SHA_C, "80%")

    assert _git(origin, "log", "-1", "--format=%s", "badges") == (
        f"Coverage of {_SHA_C}"
    )


def test_an_older_run_finishing_after_a_newer_equal_one_draws_nothing(
    badge_repo,
):
    origin = badge_repo[0]
    _publish_badge(badge_repo, _SHA_C, "80%")

    # B lies between A and C: it follows A, and C follows it.
    _publish_badge(badge_repo, _SHA_B, "70%", newer=(_SHA_C,))

    assert _git(origin, "log", "-1", "--format=%s", "badges") == (
        f"Coverage of {_SHA_C}"
    )
    assert _git(origin, "show", "badges:coverage.svg") == "80%"
