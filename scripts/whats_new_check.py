#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "jsonschema==4.26.0",
#     "pyyaml==6.0.4",
# ]
# ///
"""Validate What's New entry YAML files in a GrooveShop repository.

Checks every ``whats-new/*.yaml`` entry (ignoring ``README.md``,
``entry.schema.json`` and ``glossary.yaml``) against the Draft 2020-12 JSON
schema, filename/slug rules, canonical terminology glossary, placeholder ban,
and ``requires`` PR references.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.protocols import Validator

# The repositories a ``requires`` entry may name: the four public services.
# The publisher holds an entry until each named pull request is in its
# repository's live tag, which it can only check for a service it publishes,
# and a workflow's GITHUB_TOKEN cannot read another repository that is
# private (grooveshop-docs, grooveshop-infrastructure), so this check could
# not verify one either.
ALLOWED_REPOS: frozenset[str] = frozenset(
    {
        "grooveshop-django-api",
        "grooveshop-storefront-ui-node-nuxt",
        "grooveshop-agent-gateway",
        "grooveshop-media-stream",
    }
)
GITHUB_OWNER = "vasilistotskas"
NON_ENTRY_FILES: frozenset[str] = frozenset(
    {"README.md", "entry.schema.json", "glossary.yaml"}
)
SLUG_FILENAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*\.yaml$")
PLACEHOLDER_RE = re.compile(
    r"(?<!\w)(?:TODO|TBD|XXX|lorem\s+ipsum)(?!\w)",
    re.IGNORECASE,
)
REQUIRES_RE = re.compile(r"^(?P<repo>[a-z0-9-]+)#(?P<number>[1-9][0-9]*)$")

_DEFAULT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCHEMA_PATH = _DEFAULT_ROOT / "whats-new" / "entry.schema.json"
DEFAULT_GLOSSARY_PATH = _DEFAULT_ROOT / "whats-new" / "glossary.yaml"


class ConfigError(Exception):
    """Raised when the schema or glossary cannot be loaded or validated."""


@dataclass(frozen=True, slots=True)
class GlossaryTerm:
    en: str
    el: str
    en_pattern: re.Pattern[str]


PrCheckResult = tuple[bool, str | None]
PrChecker = Callable[[str, int], PrCheckResult]


def load_schema(schema_path: Path) -> Validator:
    """Load and validate the Draft 2020-12 entry JSON schema."""
    if not schema_path.is_file():
        raise ConfigError(f"schema file does not exist: {schema_path}")
    try:
        raw = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read schema {schema_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"schema {schema_path} must be a JSON object")
    try:
        Draft202012Validator.check_schema(raw)
    except SchemaError as exc:
        raise ConfigError(f"invalid schema {schema_path}: {exc}") from exc
    return Draft202012Validator(raw)


def load_glossary(glossary_path: Path) -> list[GlossaryTerm]:
    """Load canonical en -> el terminology terms from ``glossary.yaml``."""
    if not glossary_path.is_file():
        raise ConfigError(f"glossary file does not exist: {glossary_path}")
    try:
        raw = yaml.safe_load(glossary_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(
            f"cannot read glossary {glossary_path}: {exc}"
        ) from exc
    if not isinstance(raw, list):
        raise ConfigError(f"glossary {glossary_path} must be a YAML list")

    terms: list[GlossaryTerm] = []
    for index, item in enumerate(raw):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("en"), str)
            or not item["en"].strip()
            or not isinstance(item.get("el"), str)
            or not item["el"].strip()
        ):
            raise ConfigError(
                f"glossary {glossary_path} entry {index} must have non-empty "
                "'en' and 'el' strings"
            )
        en = item["en"]
        el = item["el"]
        terms.append(
            GlossaryTerm(
                en=en,
                el=el,
                en_pattern=re.compile(
                    rf"(?<!\w){re.escape(en)}(?!\w)",
                    re.IGNORECASE,
                ),
            )
        )
    return terms


def check_pr_exists(
    repo: str,
    number: int,
    *,
    token: str | None = None,
) -> PrCheckResult:
    """Return ``(True, None)`` when ``vasilistotskas/<repo>#<number>`` exists.

    A 404 returns ``(False, None)``. Any other HTTP or transport failure returns
    ``(False, <reason>)`` so the caller fails closed.
    """
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{repo}/pulls/{number}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "grooveshop-whats-new-check",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if response.status == 200:
                return True, None
            return False, f"unexpected HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False, None
        return False, f"GitHub API HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return False, f"GitHub API request failed: {exc.reason}"


def _entry_files(entries_dir: Path) -> list[Path]:
    if not entries_dir.exists():
        return []
    if not entries_dir.is_dir():
        raise ConfigError(f"{entries_dir} exists but is not a directory")
    files: list[Path] = []
    for path in sorted(entries_dir.iterdir(), key=lambda p: p.name):
        if not path.is_file():
            continue
        if path.name in NON_ENTRY_FILES:
            continue
        if path.suffix.lower() in {".yaml", ".yml"}:
            files.append(path)
    return files


def _check_glossary(
    rel: str,
    data: dict[str, Any],
    glossary: list[GlossaryTerm],
) -> list[str]:
    en_block = data.get("en")
    el_block = data.get("el")
    if not isinstance(en_block, dict) or not isinstance(el_block, dict):
        return []
    en_parts = [
        en_block[field]
        for field in ("title", "body")
        if isinstance(en_block.get(field), str)
    ]
    el_parts = [
        el_block[field]
        for field in ("title", "body")
        if isinstance(el_block.get(field), str)
    ]
    if not en_parts or not el_parts:
        return []
    en_text = "\n".join(en_parts)
    el_folded = "\n".join(el_parts).casefold()

    problems: list[str] = []
    for term in glossary:
        if term.en_pattern.search(en_text) and term.el.casefold() not in (
            el_folded
        ):
            problems.append(
                f"{rel}: English text uses glossary term '{term.en}', so "
                f"Greek text must use '{term.el}'"
            )
    return problems


def _check_placeholders(rel: str, data: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for key, value in sorted(data.items()):
        if not isinstance(value, dict):
            continue
        for field in ("title", "body"):
            text = value.get(field)
            if not isinstance(text, str):
                continue
            match = PLACEHOLDER_RE.search(text)
            if match:
                problems.append(
                    f"{rel}: {key}.{field} contains placeholder "
                    f"'{match.group(0)}'"
                )
    return problems


def _check_requires(
    rel: str,
    data: dict[str, Any],
    *,
    pr_checker: PrChecker | None,
) -> list[str]:
    requires = data.get("requires")
    if not isinstance(requires, list):
        return []
    problems: list[str] = []
    for item in requires:
        if not isinstance(item, str):
            continue
        match = REQUIRES_RE.match(item)
        if not match:
            continue
        repo = match.group("repo")
        number = int(match.group("number"))
        if repo not in ALLOWED_REPOS:
            problems.append(
                f"{rel}: requires '{item}' names '{repo}'; requires may name "
                f"only {', '.join(sorted(ALLOWED_REPOS))}"
            )
            continue
        if pr_checker is not None:
            exists, error = pr_checker(repo, number)
            if error is not None:
                problems.append(
                    f"{rel}: could not verify requires '{item}': {error}"
                )
            elif not exists:
                problems.append(
                    f"{rel}: requires '{item}' does not match an existing "
                    "pull request"
                )
    return problems


def check_repo(
    repo_root: Path,
    *,
    schema_path: Path = DEFAULT_SCHEMA_PATH,
    glossary_path: Path = DEFAULT_GLOSSARY_PATH,
    check_prs: bool = False,
    pr_checker: PrChecker | None = None,
    github_token: str | None = None,
) -> tuple[int, list[str]]:
    """Check all What's New entry files under ``<repo_root>/whats-new/``.

    Returns ``(checked_count, problems)``.
    """
    validator = load_schema(schema_path)
    glossary = load_glossary(glossary_path)
    entries_dir = repo_root / "whats-new"
    files = _entry_files(entries_dir)

    active_pr_checker: PrChecker | None = None
    if check_prs:
        if pr_checker is not None:
            active_pr_checker = pr_checker
        else:
            token = (
                github_token
                if github_token is not None
                else os.environ.get("GITHUB_TOKEN")
            )
            active_pr_checker = functools.partial(check_pr_exists, token=token)

    problems: list[str] = []
    seen_slugs: dict[str, str] = {}

    for path in files:
        rel = path.relative_to(repo_root).as_posix()

        if not SLUG_FILENAME_RE.match(path.name):
            problems.append(
                f"{rel}: filename must match ^[a-z0-9]+(-[a-z0-9]+)*\\.yaml$"
            )

        slug_key = path.stem.casefold()
        if slug_key in seen_slugs:
            problems.append(
                f"{rel}: duplicate slug '{path.stem}' "
                f"(conflicts with {seen_slugs[slug_key]})"
            )
        else:
            seen_slugs[slug_key] = rel

        try:
            docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
        except (OSError, yaml.YAMLError) as exc:
            problems.append(f"{rel}: invalid YAML: {exc}")
            continue

        if len(docs) != 1 or not isinstance(docs[0], dict):
            problems.append(f"{rel}: must contain a single YAML mapping")
            continue

        data: dict[str, Any] = docs[0]

        schema_errors = sorted(
            validator.iter_errors(data),
            key=lambda err: (
                [str(part) for part in err.absolute_path],
                err.message,
            ),
        )
        for err in schema_errors:
            loc = ".".join(str(part) for part in err.absolute_path)
            if loc:
                problems.append(f"{rel}: {loc}: {err.message}")
            else:
                problems.append(f"{rel}: {err.message}")

        problems.extend(_check_glossary(rel, data, glossary))
        problems.extend(_check_placeholders(rel, data))
        problems.extend(
            _check_requires(rel, data, pr_checker=active_pr_checker)
        )

    return len(files), problems


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate What's New entry YAML files in a repository.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(),
        help="Repository root containing whats-new/ (default: current dir).",
    )
    parser.add_argument(
        "--schema",
        type=Path,
        default=DEFAULT_SCHEMA_PATH,
        help="Path to whats-new/entry.schema.json.",
    )
    parser.add_argument(
        "--glossary",
        type=Path,
        default=DEFAULT_GLOSSARY_PATH,
        help="Path to whats-new/glossary.yaml.",
    )
    parser.add_argument(
        "--check-prs",
        action="store_true",
        help="Verify every requires entry against the GitHub REST API.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        count, problems = check_repo(
            args.repo_root,
            schema_path=args.schema,
            glossary_path=args.glossary,
            check_prs=args.check_prs,
        )
    except ConfigError as exc:
        sys.stderr.write(f"whats-new-check: {exc}\n")
        return 2

    if problems:
        for problem in problems:
            sys.stderr.write(f"{problem}\n")
        return 1

    label = "entry" if count == 1 else "entries"
    sys.stdout.write(f"whats-new: {count} {label} valid\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
