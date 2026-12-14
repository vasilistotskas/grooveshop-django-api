"""Unit tests for ``scripts/whats_new_declaration.py``."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = REPO_ROOT / "scripts" / "whats_new_declaration.py"


def _load():
    spec = importlib.util.spec_from_file_location(
        "whats_new_declaration", _SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


decl = _load()


def test_feat_without_declaration_fails():
    problems = decl.check_declaration(
        "feat: add gift card export",
        "Adds CSV export for gift cards.",
        ["src/giftcard/views.py"],
    )

    assert len(problems) == 1
    assert "PR body must include a 'What's new:' line" in problems[0]


def test_feat_with_none_passes():
    problems = decl.check_declaration(
        "feat(orders): internal order index",
        "Summary\n\nWhat's new: none\n",
        ["src/order/models.py"],
    )

    assert problems == []


def test_feat_with_file_in_diff_passes():
    problems = decl.check_declaration(
        "feat: add order notes",
        "Details\n\nWhat's new: whats-new/order-notes.yaml\n",
        ["src/order/models.py", "whats-new/order-notes.yaml"],
    )

    assert problems == []


def test_feat_with_file_not_in_diff_fails():
    problems = decl.check_declaration(
        "feat: add order notes",
        "What's new: whats-new/order-notes.yaml\n",
        ["src/order/models.py"],
    )

    assert problems == [
        (
            "declared What's New file 'whats-new/order-notes.yaml' is not in "
            "the pull request's changed files"
        )
    ]


def test_feat_with_cross_repo_reference_passes():
    problems = decl.check_declaration(
        "feat(builder): expose footer setting",
        "What's new: in grooveshop-storefront-ui-node-nuxt#612\n",
        ["src/builder/views.py"],
    )

    assert problems == []


def test_two_declaration_lines_fail():
    body = "What's new: whats-new/first.yaml\nWhat's new: none\n"
    problems = decl.check_declaration(
        "feat: add thing",
        body,
        ["whats-new/first.yaml"],
    )

    assert problems == [
        "PR body has 2 'What's new:' lines; expected exactly one"
    ]


@pytest.mark.parametrize(
    "title",
    [
        "docs: update releases guide",
        "chore(deps): bump ruff",
        "ci(whats-new): add entry checks",
        "refactor(order): split helper",
        "test: add schema freshness test",
    ],
)
def test_non_release_titles_pass_without_declaration(title):
    assert decl.check_declaration(title, "", []) == []


@pytest.mark.parametrize(
    "title",
    [
        "feat!: remove deprecated endpoint",
        "feat(api)!: change response shape",
        "fix(checkout): stop double charge",
        "perf(search): speed up indexing",
        "perf!: rewrite cache key",
    ],
)
def test_breaking_and_scoped_feat_fix_perf_titles_are_checked(title):
    problems = decl.check_declaration(title, "No declaration here.", [])
    assert len(problems) == 1
    assert "PR body must include a 'What's new:' line" in problems[0]

    assert decl.check_declaration(title, "What's new: none", []) == []


def test_main_reads_env_and_changed_files_file(tmp_path, monkeypatch, capsys):
    files_list = tmp_path / "files.txt"
    files_list.write_text(
        "src/releases/views.py\nwhats-new/feed-badge.yaml\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PR_TITLE", "feat(releases): add feed badge")
    monkeypatch.setenv("PR_BODY", "What's new: whats-new/feed-badge.yaml\n")

    exit_code = decl.main(["--changed-files-file", str(files_list)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == "whats-new-declaration: ok\n"
    assert captured.err == ""


def test_main_missing_title_fails_closed(monkeypatch, capsys):
    monkeypatch.delenv("PR_TITLE", raising=False)
    monkeypatch.delenv("PR_BODY", raising=False)

    exit_code = decl.main([])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "--title or PR_TITLE is required" in captured.err


@pytest.mark.parametrize(
    "line",
    [
        "What's new: none. The launch content ships elsewhere.",
        "What's new: in grooveshop-django-api#1034 (the launch entry)",
        "what's new: None",
    ],
)
def test_a_declaration_line_in_another_shape_is_malformed(line):
    problems = decl.check_declaration(
        "feat: launch", f"Summary\n\n{line}\n", ["src/a.py"]
    )

    assert problems == [
        (
            f"malformed 'What's new:' line '{line}': the line must be exactly "
            "'What's new: whats-new/<slug>.yaml', 'What's new: in "
            "<repo>#<number>' or 'What's new: none'"
        )
    ]


def test_a_typographic_apostrophe_is_read_as_a_plain_one():
    problems = decl.check_declaration(
        "fix: x", "What\u2019s new: none\n", ["src/a.py"]
    )

    assert problems == []
