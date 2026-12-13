"""Unit tests for ``scripts/whats_new_check.py``."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = REPO_ROOT / "scripts" / "whats_new_check.py"
SCHEMA_PATH = REPO_ROOT / "whats-new" / "entry.schema.json"
GLOSSARY_PATH = REPO_ROOT / "whats-new" / "glossary.yaml"


def _load():
    spec = importlib.util.spec_from_file_location("whats_new_check", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = _load()


def _valid_entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "kind": "new",
        "area": "catalog",
        "audience": "staff",
        "feature": None,
        "el": {
            "title": "Νέα φίλτρα προϊόντων",
            "body": "Μπορείτε πλέον να φιλτράρετε προϊόντα ανά κατηγορία.",
        },
        "en": {
            "title": "New product filters",
            "body": "You can now filter products by category.",
        },
    }
    entry.update(overrides)
    return entry


def _write_entry(
    repo: Path,
    filename: str,
    data: dict[str, Any] | str,
) -> Path:
    entries_dir = repo / "whats-new"
    entries_dir.mkdir(parents=True, exist_ok=True)
    target = entries_dir / filename
    if isinstance(data, str):
        target.write_text(data, encoding="utf-8")
    else:
        target.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
    return target


def test_valid_entry_passes_and_main_prints_count(tmp_path, capsys):
    _write_entry(tmp_path, "new-product-filters.yaml", _valid_entry())
    (tmp_path / "whats-new" / "README.md").write_text(
        "# Entries\n", encoding="utf-8"
    )

    exit_code = check.main(
        [
            "--repo-root",
            str(tmp_path),
            "--schema",
            str(SCHEMA_PATH),
            "--glossary",
            str(GLOSSARY_PATH),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == "whats-new: 1 entry valid\n"
    assert captured.err == ""


def test_schema_failure_is_reported(tmp_path):
    bad = _valid_entry(kind="unknown", extra_key="nope")
    _write_entry(tmp_path, "bad-schema.yaml", bad)

    count, problems = check.check_repo(
        tmp_path, schema_path=SCHEMA_PATH, glossary_path=GLOSSARY_PATH
    )

    assert count == 1
    assert any(
        "whats-new/bad-schema.yaml: kind:" in problem for problem in problems
    )
    assert any(
        "Additional properties are not allowed" in problem
        for problem in problems
    )


def test_invalid_yaml_and_multi_document_rejected(tmp_path):
    _write_entry(tmp_path, "broken-yaml.yaml", "kind: [unclosed\n")
    _write_entry(
        tmp_path,
        "multi-doc.yaml",
        "---\nkind: new\n---\nkind: fixed\n",
    )

    count, problems = check.check_repo(
        tmp_path, schema_path=SCHEMA_PATH, glossary_path=GLOSSARY_PATH
    )

    assert count == 2
    assert any("broken-yaml.yaml: invalid YAML" in p for p in problems)
    assert any(
        "multi-doc.yaml: must contain a single YAML mapping" in p
        for p in problems
    )


@pytest.mark.parametrize(
    "filename",
    ["Bad_Name.yaml", "leading-.yaml", "has--double.yaml", "wrong-ext.yml"],
)
def test_bad_filename_is_rejected(tmp_path, filename):
    _write_entry(tmp_path, filename, _valid_entry())

    count, problems = check.check_repo(
        tmp_path, schema_path=SCHEMA_PATH, glossary_path=GLOSSARY_PATH
    )

    assert count == 1
    assert problems == [
        (
            f"whats-new/{filename}: filename must match "
            r"^[a-z0-9]+(-[a-z0-9]+)*\.yaml$"
        )
    ]


def test_duplicate_slug_case_insensitive_is_rejected(tmp_path):
    _write_entry(tmp_path, "My-Feature.yaml", _valid_entry())
    _write_entry(tmp_path, "my-feature.yaml", _valid_entry())

    count, problems = check.check_repo(
        tmp_path, schema_path=SCHEMA_PATH, glossary_path=GLOSSARY_PATH
    )

    assert count == 2
    assert any(
        "whats-new/my-feature.yaml: duplicate slug 'my-feature'" in p
        for p in problems
    )


def test_glossary_hit_passes_and_miss_fails(tmp_path):
    _write_entry(
        tmp_path,
        "avatar-ok.yaml",
        _valid_entry(
            en={
                "title": "Upload an avatar in settings",
                "body": "Use the Page Builder to preview it.",
            },
            el={
                "title": "Ανεβάστε εικόνα προφίλ στις ρυθμίσεις",
                "body": "Χρησιμοποιήστε το Page Builder για προεπισκόπηση.",
            },
        ),
    )
    _write_entry(
        tmp_path,
        "avatar-miss.yaml",
        _valid_entry(
            en={
                "title": "New avatar upload",
                "body": "Staff can now upload an avatar.",
            },
            el={
                "title": "Νέα φωτογραφία χρήστη",
                "body": "Το προσωπικό μπορεί να ανεβάσει φωτογραφία.",
            },
        ),
    )

    count, problems = check.check_repo(
        tmp_path, schema_path=SCHEMA_PATH, glossary_path=GLOSSARY_PATH
    )

    assert count == 2
    assert problems == [
        (
            "whats-new/avatar-miss.yaml: English text uses glossary term "
            "'Avatar', so Greek text must use 'Εικόνα προφίλ'"
        )
    ]


def test_glossary_matches_whole_words_only(tmp_path):
    _write_entry(
        tmp_path,
        "alerting-word.yaml",
        _valid_entry(
            en={
                "title": "Faster alerting for orders",
                "body": "Alerts are delivered sooner.",
            },
            el={
                "title": "Ταχύτερες ειδοποιήσεις παραγγελιών",
                "body": "Οι ειδοποιήσεις φτάνουν πιο γρήγορα.",
            },
        ),
    )

    count, problems = check.check_repo(
        tmp_path, schema_path=SCHEMA_PATH, glossary_path=GLOSSARY_PATH
    )

    assert count == 1
    assert problems == []


@pytest.mark.parametrize("token", ["TODO", "tbd", "XXX", "Lorem Ipsum"])
def test_placeholders_are_refused(tmp_path, token):
    _write_entry(
        tmp_path,
        "has-placeholder.yaml",
        _valid_entry(
            el={
                "title": "Νέα λειτουργία",
                "body": f"Περιγραφή {token} εδώ.",
            },
        ),
    )

    count, problems = check.check_repo(
        tmp_path, schema_path=SCHEMA_PATH, glossary_path=GLOSSARY_PATH
    )

    assert count == 1
    assert problems == [
        (
            "whats-new/has-placeholder.yaml: el.body contains placeholder "
            f"'{token}'"
        )
    ]


def test_requires_rejects_unknown_repo(tmp_path):
    _write_entry(
        tmp_path,
        "bad-requires.yaml",
        _valid_entry(requires=["other-org-repo#12"]),
    )

    count, problems = check.check_repo(
        tmp_path, schema_path=SCHEMA_PATH, glossary_path=GLOSSARY_PATH
    )

    assert count == 1
    assert problems == [
        (
            "whats-new/bad-requires.yaml: requires 'other-org-repo#12' "
            "names 'other-org-repo'; requires may name only "
            "grooveshop-agent-gateway, grooveshop-django-api, "
            "grooveshop-media-stream, grooveshop-storefront-ui-node-nuxt"
        )
    ]


@pytest.mark.parametrize(
    "repo", ["grooveshop-infrastructure", "grooveshop-docs"]
)
def test_requires_refuses_a_private_repository(tmp_path, repo):
    # Neither the publisher nor a workflow's token can read a private
    # repository, so an entry could never be released or verified.
    _write_entry(
        tmp_path,
        "private-requires.yaml",
        _valid_entry(requires=[f"{repo}#3"]),
    )

    _, problems = check.check_repo(
        tmp_path, schema_path=SCHEMA_PATH, glossary_path=GLOSSARY_PATH
    )

    assert len(problems) == 1
    assert f"names '{repo}'" in problems[0]


def test_check_prs_verifies_existence_and_fails_closed(tmp_path):
    _write_entry(
        tmp_path,
        "with-requires.yaml",
        _valid_entry(
            requires=[
                "grooveshop-django-api#1032",
                "grooveshop-storefront-ui-node-nuxt#999999",
                "grooveshop-agent-gateway#50",
            ]
        ),
    )
    calls: list[tuple[str, int]] = []

    def fake_pr_checker(repo: str, number: int) -> tuple[bool, str | None]:
        calls.append((repo, number))
        if (repo, number) == ("grooveshop-django-api", 1032):
            return True, None
        if (repo, number) == ("grooveshop-storefront-ui-node-nuxt", 999999):
            return False, None
        return False, "GitHub API HTTP 503"

    count, problems = check.check_repo(
        tmp_path,
        schema_path=SCHEMA_PATH,
        glossary_path=GLOSSARY_PATH,
        check_prs=True,
        pr_checker=fake_pr_checker,
    )

    assert count == 1
    assert calls == [
        ("grooveshop-django-api", 1032),
        ("grooveshop-storefront-ui-node-nuxt", 999999),
        ("grooveshop-agent-gateway", 50),
    ]
    assert problems == [
        (
            "whats-new/with-requires.yaml: requires "
            "'grooveshop-storefront-ui-node-nuxt#999999' does not match an "
            "existing pull request"
        ),
        (
            "whats-new/with-requires.yaml: could not verify requires "
            "'grooveshop-agent-gateway#50': GitHub API HTTP 503"
        ),
    ]


def test_this_repos_own_whats_new_directory_passes():
    count, problems = check.check_repo(
        REPO_ROOT,
        schema_path=SCHEMA_PATH,
        glossary_path=GLOSSARY_PATH,
    )

    entries = [
        path
        for path in (REPO_ROOT / "whats-new").glob("*.yaml")
        if path.name not in check.NON_ENTRY_FILES
    ]
    assert count == len(entries)
    assert problems == []


def test_missing_schema_fails_closed(tmp_path, capsys):
    exit_code = check.main(
        [
            "--repo-root",
            str(tmp_path),
            "--schema",
            str(tmp_path / "missing.json"),
            "--glossary",
            str(GLOSSARY_PATH),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "schema file does not exist" in captured.err
