#!/usr/bin/env bash
# Says whether a pull request touched a contract document of its kind:
# prints ``relevant=true`` or ``relevant=false`` (and nothing else) on
# stdout, the reason for a refusal on stderr.
#
#   pr-scope.sh KIND WATCHED_FILE REPOSITORY PULL_NUMBER
#
# WATCHED_FILE is watched.txt: ``<kind> <path prefix>`` lines. A file counts
# under its new path and under the path it was renamed from, so moving
# schema.yml out of a watched path is a change to it too.
#
# It refuses (exit 1, no stdout) rather than answer "not relevant" when it
# cannot be sure: a failed read, or a file list shorter than the pull
# request's ``changed_files`` (the files endpoint stops at 3,000 files). A
# check that passes on a list it could not read lets a contract change
# merge unchecked.
#
# Needs gh with GH_TOKEN (read access to the pull request).
set -euo pipefail

kind=$1
watched=$2
repository=$3
pr=$4

changed=$(gh api "repos/$repository/pulls/$pr" --jq .changed_files)
[[ $changed =~ ^[0-9]+$ ]] \
  || { echo "cannot read how many files pull request $pr changed" >&2; exit 1; }

# One ``filename<TAB>previous filename`` row per file; the second is empty
# unless the file was renamed.
rows=$(gh api "repos/$repository/pulls/$pr/files" --paginate \
  --jq '.[] | "\(.filename)\t\(.previous_filename // "")"')
listed=$(awk 'NF { n++ } END { print n + 0 }' <<<"$rows")
if (( listed < changed )); then
  echo "pull request $pr changed $changed files and GitHub listed $listed: the contract check cannot tell whether a contract document is among them; split the pull request" >&2
  exit 1
fi
paths=$(tr '\t' '\n' <<<"$rows")

relevant=false
while read -r watched_kind prefix; do
  case $watched_kind in '' | '#'*) continue ;; esac
  [[ $watched_kind == "$kind" ]] || continue
  if awk -v prefix="$prefix" 'index($0, prefix) == 1 { found = 1 } END { exit !found }' <<<"$paths"; then
    relevant=true
  fi
done <"$watched"
echo "relevant=$relevant"
