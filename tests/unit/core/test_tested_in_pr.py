"""What ``.github/scripts/tested_in_pr.sh`` accepts as "already tested".

A push to ``main`` it certifies skips every test job and releases, so each
way it can be wrong is a test here. The script runs against a stub ``gh``
that applies the script's own ``--jq`` filters, with the real ``jq``, to
answers shaped like the API's. The stub refuses any other call, an artifact
read among them.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

_GITHUB = Path(__file__).resolve().parents[3] / ".github"
_SCRIPT = _GITHUB / "scripts" / "tested_in_pr.sh"
_JOBS = yaml.safe_load(
    (_GITHUB / "workflows" / "ci.yml").read_text(encoding="utf-8")
)["jobs"]
_RECORDING_JOB = _JOBS["tested-in-pr"]

_SHA = "a" * 40
_BEFORE = "b" * 40
_HEAD = "c" * 40
_MERGE = "d" * 40
_OLDER = "e" * 40
_TREE = "f" * 40
_CI_TREE = "1" * 40
_OTHER = "2" * 40

_STUB_GH = r"""#!/usr/bin/env bash
[[ $1 == api ]] || exit 2
shift
paginate=
while (($#)); do
  case $1 in
    --paginate) paginate=1 ;;
    --jq) filter=$2; shift ;;
    *) path=$1 ;;
  esac
  shift
done
repo=repos/owner/repo
case $path in
  "$repo/commits/$SHA/pulls") name=pulls ;;
  "$repo/git/trees/$SHA") name=pushed_listing ;;
  "$repo/git/trees/$BEFORE") name=before_listing ;;
  "$repo/actions/runs?head_sha=$HEAD&event=pull_request&per_page=100")
    name=runs ;;
  "$repo/actions/runs/123/jobs?filter=latest&per_page=100")
    [[ $paginate ]] || { echo "the jobs read is not paginated" >&2; exit 2; }
    name=jobs ;;
  "$repo/git/commits/$MERGE") name=merge ;;
  "$repo/git/commits/$SHA") name=pushed ;;
  *) echo "unexpected gh call: $path" >&2; exit 2 ;;
esac
[[ $FAIL != "$name" ]] || { echo "gh: HTTP 502" >&2; exit 1; }
jq -r "$filter" "$FIXTURES/$name.json"
"""


def _run_entry(**changes) -> dict:
    return {
        "id": 123,
        "html_url": "https://example.test/runs/123",
        "path": ".github/workflows/ci.yml",
        "head_sha": _HEAD,
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "head_repository": {"full_name": "owner/repo"},
        "created_at": "2026-01-02T00:00:00Z",
        **changes,
    }


def _answers() -> dict:
    """A push whose test merge was tested by a green run.

    Job and step names come from ``ci.yml``, so renaming the step the
    script reads, or its job, fails here.
    """
    jobs = [
        {"name": job["name"], "conclusion": "success", "steps": []}
        for job in _JOBS.values()
        if "name" in job
    ]
    (recording,) = (j for j in jobs if j["name"] == _RECORDING_JOB["name"])
    step = _RECORDING_JOB["steps"][0]["name"]
    recording["steps"] = [
        {
            "name": step.replace("${{ github.sha }}", _MERGE),
            "conclusion": "success",
        }
    ]
    listing = {"tree": [{"path": ".github", "sha": _CI_TREE}]}
    return {
        "pulls": [{"merge_commit_sha": _SHA, "head": {"sha": _HEAD}}],
        "pushed_listing": listing,
        "before_listing": copy.deepcopy(listing),
        "runs": {"workflow_runs": [_run_entry()]},
        "jobs": {"jobs": jobs},
        "merge": {
            "tree": {"sha": _TREE},
            "parents": [{"sha": _BEFORE}, {"sha": _HEAD}],
        },
        "pushed": {"tree": {"sha": _TREE}},
    }


def _certify(
    tmp_path: Path,
    answers: dict,
    *,
    fail: str = "",
    before: str = _BEFORE,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(_STUB_GH, encoding="utf-8", newline="\n")
    gh.chmod(0o755)
    for name, answer in answers.items():
        (tmp_path / f"{name}.json").write_text(
            json.dumps(answer), encoding="utf-8"
        )
    return subprocess.run(
        [shutil.which("bash") or "bash", str(_SCRIPT), _SHA, before],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_WORKFLOW_REF": "owner/repo/.github/workflows/ci.yml@x",
            "SHA": _SHA,
            "BEFORE": before,
            "HEAD": _HEAD,
            "MERGE": _MERGE,
            "FIXTURES": str(tmp_path),
            "FAIL": fail,
        },
    )


def test_the_recording_step_is_the_first_of_its_job():
    """Nothing runs before it, and only a pull request run records."""
    step = _RECORDING_JOB["steps"][0]

    assert step == {
        "name": "Test merge ${{ github.sha }}",
        "if": "github.event_name == 'pull_request'",
        "run": "true",
    }


def test_a_tested_merge_with_the_pushed_tree_is_a_certificate(tmp_path):
    """It names the run it trusted: the coverage badge reads its figures."""
    result = _certify(tmp_path, _answers())

    assert result.returncode == 0, result.stderr
    assert result.stdout == "run-id=123\ntested=true\n"


def _job(answers: dict, name: str) -> dict:
    (job,) = (j for j in answers["jobs"]["jobs"] if j["name"] == name)
    return job


def _merge_step(answers: dict) -> dict:
    return _job(answers, _RECORDING_JOB["name"])["steps"][0]


def _runs(*runs: dict):
    return lambda a: a["runs"].update(workflow_runs=list(runs))


def _move_the_step(answers: dict) -> None:
    recording = _job(answers, _RECORDING_JOB["name"])
    _job(answers, "Code Quality")["steps"] = recording["steps"]
    recording["steps"] = []


_NOT_TESTED = {
    "no_pr": (
        lambda a: a.update(pulls=[]),
        "is not the merge commit of one PR",
    ),
    "a_pr_that_only_contains_the_sha": (
        lambda a: a["pulls"][0].update(merge_commit_sha=_OTHER),
        "is not the merge commit of one PR",
    ),
    "two_prs": (
        lambda a: a["pulls"].append(
            {"merge_commit_sha": _SHA, "head": {"sha": _OTHER}}
        ),
        "is not the merge commit of one PR",
    ),
    "workflow_changed": (
        lambda a: a["pushed_listing"]["tree"][0].update(sha=_OTHER),
        "changes .github/",
    ),
    "no_run": (_runs(), "no .github/workflows/ci.yml run"),
    "only_another_workflow": (
        _runs(_run_entry(path=".github/workflows/other.yml")),
        "no .github/workflows/ci.yml run",
    ),
    "only_another_head": (
        _runs(_run_entry(head_sha=_OTHER)),
        "no .github/workflows/ci.yml run",
    ),
    "a_newer_run_failed": (
        _runs(
            _run_entry(
                id=124,
                conclusion="failure",
                created_at="2026-01-03T00:00:00Z",
            ),
            _run_entry(),
        ),
        "is completed (failure)",
    ),
    "a_newer_run_failed_listed_last": (
        _runs(
            _run_entry(),
            _run_entry(
                id=124,
                conclusion="failure",
                created_at="2026-01-03T00:00:00Z",
            ),
        ),
        "is completed (failure)",
    ),
    "still_running": (
        _runs(_run_entry(status="in_progress", conclusion=None)),
        "is in_progress (null)",
    ),
    "re_run": (_runs(_run_entry(run_attempt=2)), "was re-run (attempt 2)"),
    "from_a_fork": (
        _runs(_run_entry(head_repository={"full_name": "fork/repo"})),
        "is from another repository (fork/repo)",
    ),
    "from_a_deleted_fork": (
        _runs(_run_entry(head_repository=None)),
        "is from another repository (null)",
    ),
    "a_test_job_skipped": (
        lambda a: _job(a, "Migration Check").update(conclusion="skipped"),
        "did not run Migration Check to success",
    ),
    "a_test_job_missing": (
        lambda a: a["jobs"]["jobs"].remove(_job(a, "Coverage Gate")),
        "did not run Coverage Gate to success",
    ),
    "a_run_from_before_the_step": (
        lambda a: _job(a, _RECORDING_JOB["name"]).update(steps=[]),
        "does not name its test merge",
    ),
    "the_step_did_not_succeed": (
        lambda a: _merge_step(a).update(conclusion="skipped"),
        "does not name its test merge",
    ),
    "the_step_names_no_commit": (
        lambda a: _merge_step(a).update(name="Test merge ${{ github.sha }}"),
        "does not name its test merge",
    ),
    "the_step_in_another_job": (
        _move_the_step,
        "does not name its test merge",
    ),
    "two_named_merges": (
        lambda a: _job(a, _RECORDING_JOB["name"])["steps"].append(
            {"name": f"Test merge {_OTHER}", "conclusion": "success"}
        ),
        "does not name its test merge",
    ),
    "merged_into_an_older_base": (
        lambda a: a["merge"].update(parents=[{"sha": _OLDER}, {"sha": _HEAD}]),
        "not the previous tip",
    ),
    "merge_of_another_head": (
        lambda a: a["merge"].update(
            parents=[{"sha": _BEFORE}, {"sha": _OTHER}]
        ),
        "is not a test merge of PR head",
    ),
    "not_a_merge": (
        lambda a: a["merge"].update(parents=[{"sha": _BEFORE}]),
        "is not a test merge of PR head",
    ),
    "three_parents": (
        lambda a: a["merge"]["parents"].append({"sha": _OTHER}),
        "is not a test merge of PR head",
    ),
    "another_tree": (
        lambda a: a["pushed"].update(tree={"sha": _OTHER}),
        "the merged tree differs from the tested merge",
    ),
}


@pytest.mark.parametrize("case", _NOT_TESTED)
def test_anything_else_is_not_tested(tmp_path, case):
    change, reason = _NOT_TESTED[case]
    answers = _answers()
    change(answers)

    result = _certify(tmp_path, answers)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "tested=false\n"
    assert reason in result.stderr


@pytest.mark.parametrize("before", ["", "0" * 40])
def test_a_push_without_a_previous_tip_is_not_tested(tmp_path, before):
    result = _certify(tmp_path, _answers(), before=before)

    assert result.stdout == "tested=false\n"
    assert "no previous tip of main" in result.stderr


@pytest.mark.parametrize(
    "read",
    [
        "pulls",
        "pushed_listing",
        "before_listing",
        "runs",
        "jobs",
        "merge",
        "pushed",
    ],
)
def test_a_failed_api_read_says_nothing(tmp_path, read):
    """No output leaves ``tested`` unset, which runs everything."""
    result = _certify(tmp_path, _answers(), fail=read)

    assert result.returncode != 0
    assert result.stdout == ""


def _no_github_folder(answers: dict) -> None:
    answers["pushed_listing"] = {"tree": []}
    answers["before_listing"] = {"tree": []}


def _null_trees(answers: dict) -> None:
    answers["merge"]["tree"] = {"sha": None}
    answers["pushed"]["tree"] = {"sha": None}


@pytest.mark.parametrize("change", [_no_github_folder, _null_trees])
def test_two_answers_that_name_nothing_are_not_equal(tmp_path, change):
    answers = _answers()
    change(answers)

    result = _certify(tmp_path, answers)

    assert result.returncode != 0
    assert result.stdout == ""
    assert result.stderr.startswith("cannot read ")


def _replay_base(
    tmp_path: Path, *, event: str, before: str
) -> tuple[str, dict[str, str]]:
    """Run Migration Check's base step on a test merge checkout.

    ``main`` moved after the branch was cut: the merge's first parent is
    the newer tip. Returns what the step chose and the commits by name.
    """

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def commit(name: str) -> str:
        git("commit", "-q", "--allow-empty", "-m", name)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    commits = {"cut": commit("cut")}
    git("checkout", "-q", "-b", "pr")
    commits["head"] = commit("head")
    git("checkout", "-q", "main")
    commits["tip"] = commit("tip")
    git("checkout", "-q", "--detach")
    git("merge", "-q", "--no-ff", "-m", "test merge", "pr")

    (step,) = (s for s in _JOBS["migrations"]["steps"] if s.get("id") == "base")
    output = tmp_path / "output"
    subprocess.run(
        [shutil.which("bash") or "bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        capture_output=True,
        check=True,
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_EVENT_NAME": event,
            "GITHUB_OUTPUT": str(output),
            "PUSH_BEFORE": commits.get(before, before),
        },
    )
    chosen = dict(
        line.split("=", 1) for line in output.read_text().splitlines()
    )
    return chosen["sha"], commits


@pytest.mark.parametrize(
    ("event", "before", "base"),
    [
        # ``before`` of a synchronize event is the branch's previous head.
        ("pull_request", "head", "tip"),
        ("push", "cut", "cut"),
        ("workflow_dispatch", "", "tip"),
    ],
)
def test_migration_check_replays_from_the_base_the_run_holds(
    tmp_path, event, before, base
):
    chosen, commits = _replay_base(tmp_path, event=event, before=before)

    assert chosen == commits[base]
