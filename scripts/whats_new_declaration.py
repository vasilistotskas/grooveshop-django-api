#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
"""Verify that a pull request declares its What's New entry in its body.

Pull requests whose title starts with ``feat``, ``fix``, or ``perf`` (Angular
conventional format, optional scope and ``!``) must include exactly one line
matching:

    What's new: whats-new/<slug>.yaml
    What's new: in <repo>#<number>
    What's new: none

When a file path is declared, that file must be in the pull request's changed
files. Other PR titles pass without a declaration.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path

RELEASE_TITLE_RE = re.compile(r"^(?:feat|fix|perf)(?:\([^)]+\))?!?:")
DECLARATION_RE = re.compile(
    r"^What's new: (whats-new/[a-z0-9-]+\.yaml|in [a-z-]+#[0-9]+|none)$"
)


def title_requires_declaration(title: str) -> bool:
    """Return True when ``title`` starts with ``feat``, ``fix``, or ``perf``."""
    return bool(RELEASE_TITLE_RE.match(title.strip()))


def check_declaration(
    title: str,
    body: str,
    changed_files: Iterable[str],
) -> list[str]:
    """Return a list of declaration problems (empty when valid)."""
    if not title_requires_declaration(title):
        return []

    # Editors turn the apostrophe into a typographic one; read both.
    declared = [
        line.strip().replace("\u2019", "'")
        for line in body.splitlines()
        if line.strip().replace("\u2019", "'").lower().startswith("what's new:")
    ]
    malformed = [line for line in declared if not DECLARATION_RE.match(line)]
    if malformed:
        return [
            (
                f"malformed 'What's new:' line '{line}': the line must be "
                "exactly 'What's new: whats-new/<slug>.yaml', "
                "'What's new: in <repo>#<number>' or 'What's new: none'"
            )
            for line in malformed
        ]
    matches = [
        match.group(1)
        for line in declared
        if (match := DECLARATION_RE.match(line)) is not None
    ]

    if not matches:
        return [
            (
                "PR body must include a 'What's new:' line: "
                "'What's new: whats-new/<slug>.yaml', "
                "'What's new: in <repo>#<number>', or 'What's new: none'"
            )
        ]
    if len(matches) > 1:
        return [
            (
                f"PR body has {len(matches)} 'What's new:' lines; "
                "expected exactly one"
            )
        ]

    value = matches[0]
    if value.startswith("whats-new/"):
        changed = {entry.strip() for entry in changed_files if entry.strip()}
        if value not in changed:
            return [
                (
                    f"declared What's New file '{value}' is not in the pull "
                    "request's changed files"
                )
            ]
    return []


def _read_changed_files(
    cli_files: list[str],
    files_file: Path | None,
) -> list[str]:
    result = list(cli_files)
    if files_file is not None:
        if not files_file.is_file():
            raise OSError(f"changed-files file does not exist: {files_file}")
        result.extend(files_file.read_text(encoding="utf-8").splitlines())
    env_files = os.environ.get("PR_CHANGED_FILES", "")
    if env_files:
        result.extend(env_files.splitlines())
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check the What's New declaration in a pull request body.",
    )
    parser.add_argument(
        "--title",
        default=None,
        help="Pull request title (defaults to PR_TITLE env var).",
    )
    parser.add_argument(
        "--body",
        default=None,
        help="Pull request body (defaults to PR_BODY env var).",
    )
    parser.add_argument(
        "--changed-file",
        action="append",
        default=[],
        help="A file path changed by the pull request (repeatable).",
    )
    parser.add_argument(
        "--changed-files-file",
        type=Path,
        default=None,
        help="Path to a newline-separated list of changed file paths.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    title = args.title if args.title is not None else os.environ.get("PR_TITLE")
    if title is None:
        sys.stderr.write(
            "whats-new-declaration: --title or PR_TITLE is required\n"
        )
        return 2
    body = args.body if args.body is not None else os.environ.get("PR_BODY", "")
    try:
        changed_files = _read_changed_files(
            args.changed_file, args.changed_files_file
        )
    except OSError as exc:
        sys.stderr.write(f"whats-new-declaration: {exc}\n")
        return 2

    problems = check_declaration(title, body, changed_files)
    if problems:
        for problem in problems:
            sys.stderr.write(f"{problem}\n")
        return 1

    sys.stdout.write("whats-new-declaration: ok\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
