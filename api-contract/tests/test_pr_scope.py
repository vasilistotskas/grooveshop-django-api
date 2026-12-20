"""pr-scope.sh against a stub ``gh`` that answers from JSON fixtures.

The stub runs the real ``--jq`` filter the script passes, with jq, so a
filter that drops a field fails here.

Run: python3 -I -m unittest discover -s api-contract/tests
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "pr-scope.sh"
WATCHED = (
    "# the files whose change makes the check run\n"
    "django schema.yml\n"
    "django api-contract/\n"
    "storefront openapi/schema.yml\n"
)

STUB_GH = r"""#!/usr/bin/env bash
filter=
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  [[ ${args[i]} == --jq ]] && filter=${args[i + 1]}
done
[[ -z ${FILES_API_ERROR:-} || $2 != */files ]] || { echo "gh: HTTP 502" >&2; exit 1; }
[[ -z ${PULL_API_ERROR:-} || $2 == */files ]] || { echo "gh: HTTP 502" >&2; exit 1; }
case "$2" in
  */files) jq -r "$filter" "$FILES_JSON" ;;
  *) jq -r "$filter" "$PULL_JSON" ;;
esac
"""


def scope(
    files: list[dict[str, str]],
    kind: str = "django",
    changed_files: int | None = None,
    **env: str,
) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "bin").mkdir()
        gh = root / "bin" / "gh"
        gh.write_text(STUB_GH, encoding="utf-8")
        gh.chmod(0o755)
        (root / "files.json").write_text(json.dumps(files), encoding="utf-8")
        (root / "pull.json").write_text(
            json.dumps(
                {
                    "changed_files": len(files)
                    if changed_files is None
                    else changed_files
                }
            ),
            encoding="utf-8",
        )
        (root / "watched.txt").write_text(WATCHED, encoding="utf-8")
        return subprocess.run(
            [
                "bash",
                str(SCRIPT),
                kind,
                str(root / "watched.txt"),
                "owner/repo",
                "7",
            ],
            capture_output=True,
            text=True,
            check=False,
            env={
                "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "FILES_JSON": str(root / "files.json"),
                "PULL_JSON": str(root / "pull.json"),
                **env,
            },
        )


class PrScope(unittest.TestCase):
    def test_a_changed_contract_document_is_relevant(self) -> None:
        result = scope([{"filename": "schema.yml"}, {"filename": "a.py"}])
        self.assertEqual(
            (result.returncode, result.stdout), (0, "relevant=true\n")
        )

    def test_other_files_are_not_relevant(self) -> None:
        result = scope([{"filename": "src/a.py"}, {"filename": "docs/x.md"}])
        self.assertEqual(
            (result.returncode, result.stdout), (0, "relevant=false\n")
        )

    def test_only_the_rules_of_its_own_kind_count(self) -> None:
        files = [{"filename": "openapi/schema.yml"}]
        self.assertEqual(scope(files, kind="django").stdout, "relevant=false\n")
        self.assertEqual(
            scope(files, kind="storefront").stdout, "relevant=true\n"
        )

    def test_a_document_moved_out_of_a_watched_path_is_relevant(self) -> None:
        result = scope(
            [{"filename": "docs/schema.yml", "previous_filename": "schema.yml"}]
        )
        self.assertEqual(
            (result.returncode, result.stdout), (0, "relevant=true\n")
        )

    def test_a_document_moved_into_a_watched_path_is_relevant(self) -> None:
        result = scope(
            [{"filename": "schema.yml", "previous_filename": "docs/schema.yml"}]
        )
        self.assertEqual(result.stdout, "relevant=true\n")

    def test_a_file_list_shorter_than_the_pull_request_is_refused(self) -> None:
        result = scope([{"filename": "src/a.py"}], changed_files=3001)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("changed 3001 files and GitHub listed 1", result.stderr)

    def test_a_failed_file_listing_is_refused(self) -> None:
        result = scope([{"filename": "src/a.py"}], FILES_API_ERROR="1")
        self.assertEqual((result.returncode, result.stdout), (1, ""))

    def test_a_failed_file_count_is_refused(self) -> None:
        result = scope([{"filename": "src/a.py"}], PULL_API_ERROR="1")
        self.assertEqual((result.returncode, result.stdout), (1, ""))


if __name__ == "__main__":
    unittest.main()
