"""Gates in the GitHub workflows that must fail closed.

``docker.yml`` pushes the image every deploy pins, ``ci.yml``'s release
job releases every run in turn, and ``api-contract.yml`` /
``api-contract-check.yml`` hold pull requests to the API contract. Each check here fails when the guarded line is reverted.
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
