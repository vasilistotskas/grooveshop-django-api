# CI/CD

The GitHub Actions workflows of this repository: what must be green to merge, when `main` releases, and
when it skips tests. Read it before you change a workflow or when a check fails or a release does not
happen.

## What must be green

| Check | Workflow | Role |
|---|---|---|
| **CI Gate** | `ci.yml` | Green when every job it needs succeeded, or was skipped for a reason |
| **API contract** | `api-contract.yml` | The committed schemas can be live beside the deployed storefront and gateway |

`CI Gate` always reports. A job may be skipped only when the change holds no code, or the push was already
tested in its PR.

`ci.yml` starts on every pull request to `main`, without `paths-ignore`: GitHub leaves the required checks
of a skipped workflow "Pending", which blocks the merge forever. A docs-only pull request runs `Changes`,
`Already tested in its PR` and the gate. The ignored paths are defined once, in
`.github/scripts/ignored_paths.sh`, and `tests/unit/core/test_release_target_ignores.py` keeps them equal to
`on.push.paths-ignore`.

Keep `paths-ignore` on `push`: `release_target.sh` relies on a docs-only push starting no run.

`ci.yml` has no `merge_group` trigger. Add it before you enable a merge queue, or the gate never reports.

## When a branch is behind `main`

You may merge a branch that is behind `main` when its files do not overlap what landed since it branched.
Unless its test merge was into the tip of `main` it lands on, `main` runs the full suite before it releases,
so nothing untested ships. `main` can be red for that one run.

**Update the branch first** when the files overlap, or when either side touched a migration, `schema.yml`
or `uv.lock`.

A new push cancels the superseded run of a pull request. A run on `main` is never cancelled.

## Jobs of `ci.yml`

| Job | What it does |
|---|---|
| Changes | Decides whether a pull request touches code (`.github/scripts/pr_touches_code.sh`) |
| Already tested in its PR | On a push to `main`, decides whether to skip the tests ([below](#when-main-skips-its-tests)) |
| Security Scan | Trivy filesystem scan. `HIGH` or `CRITICAL` fails. Runs on every push and PR with code |
| Code Quality | Ruff format and lint, `ty check`, `lint-imports`, OpenAPI validation, and the committed `schema.yml` and `allauth-schema.yml` matching the code |
| Migration Check | Replays a deploy ([below](#migration-check)) |
| Test durations | Writes the times the shards split from |
| Testing | 10 pytest shards against PostgreSQL 18, Redis and Meilisearch |
| Testing (multi-tenant lane) | `tests_mt` serially with the real tenant router and middleware |
| Coverage Gate | Combines the shards' coverage, enforces `fail_under`, merges their test durations |
| Coverage figures, Coverage badge | `main` only: draw the README badge |
| CI Gate | The one required check |
| Release | `main` only ([below](#releases)) |

A new job that tests code goes in the gate's `needs` and, by its name, in `REQUIRED_JOBS` of
`.github/scripts/tested_in_pr.sh`. `tests/unit/core/test_release_target_ignores.py` fails otherwise.

### Testing

- Each shard builds one database and copies it for each xdist worker, one worker per vCPU.
- Each shard runs `npm ci`, for the tests that build the stylesheet or [read the admin in
  Chrome](testing.md#pages-of-the-admin-in-a-browser).
- The multi-tenant lane migrates its three store schemas at the same time (`mt_store_schemas`,
  `tests_mt/conftest.py`).

### Migration Check

1. Migrate at the base commit: the test merge's first parent on a pull request, the previous tip of
   `main` on a push.
2. Run `makemigrations --check` and `migration_preflight` with the head's code.
3. Apply the head's migrations on both django-tenants paths (`--shared`, then the `webside` schema).

### Coverage badge

`.github/workflows/coverage-badge.yml` writes `coverage.svg` to the `badges` branch, and nothing else. The
storefront, media stream and gateway call it too. Both badge jobs are `continue-on-error`, so a badge never
turns `main` red, and an older commit's badge never replaces a newer one. When the push was already tested,
the figures come from the pull request's run.

## When `main` skips its tests

A `pull_request` run does not test the head. It tests GitHub's test merge of the head into `main`, the
commit in `github.sha`. So a push to `main` is "already tested" when all of these hold:

1. The sha is the merge commit of one merged pull request.
2. The push changes nothing under `.github/`.
3. The newest run of `ci.yml` for that PR head succeeded, on its first attempt, from this repository.
4. Every job that tests code succeeded in it. So a green docs-only run, which skipped them, does not count.
5. Its test merge was of the previous tip of `main` and the PR head.
6. That test merge and the push have the same tree.

The tree alone is not enough, because Migration Check replays a deploy from the first parent. A replay from
an older commit can pass a migration the next deploy refuses. GitHub does not rebuild the test merge each
time `main` moves ([changelog](https://github.blog/changelog/2026-02-19-changes-to-test-merge-commit-generation-for-pull-requests/)),
and a release's version commit also changes the tree. Both mean a full run.

**Where the tested commit comes from.** The first step of `Already tested in its PR` is named `Test merge
<github.sha>`, and `tested_in_pr.sh` reads that name from the run's job list. Actions writes it before any
step runs. No artifact, log or `refs/pull/N/merge` counts, because a pull request can write the first two
and GitHub rebuilds the last. Keep it the job's first step, under that name.

A pull request can change the name only by changing the workflow, and then the push runs in full. A person
with write access could still have a second run name a commit; a fork cannot.

`.github/scripts/tested_in_pr.sh` holds the rule. A failed API read, or an answer that is not an object id,
stops it, and everything runs.
`tests/unit/core/test_tested_in_pr.py` holds each refusal.

## Releases

- python-semantic-release cuts the version, changelog and GitHub release on `main`, run from the locked
  `dev` group. Its version commit carries the re-locked `uv.lock` (`build_command` and `assets` in
  `pyproject.toml`).
- The published release triggers `docker.yml`. A manual dispatch builds a branch, and takes only a
  pre-release `image_tag` such as `v1.2.3-mt.1`, so it cannot overwrite a release.
- Nothing goes to PyPI: this is an application, not a library.
- Release jobs run one at a time and each waits its turn (`queue: max`).

A release job may find `main` ahead of the commit it tested. `.github/scripts/release_target.sh` holds
every case:

| Ahead of the tested commit | The job |
|---|---|
| Only commits that start no run (docs merges, the bot's version commits) | Releases from the tip |
| A later code commit whose run is alive or green | Leaves the release to that run, with a warning |
| A later code commit whose run failed or was cancelled | Fails. Get `main` green, then re-run that release job |

A release that does not happen is always a warning or a red job, never a silent green. Nothing is released
while `main` is red.

## The other workflows

- **`api-contract.yml`** calls `api-contract-check.yml`, which compares the PR's documents with what is live
  in production and staging ([API contract](../api-contract/README.md)). The storefront and gateway call
  the same workflow. It always reports, so it can be required. A PR that touches no contract document
  passes at once; `pr-scope.sh` refuses when it cannot read the whole file list.
- **`api-contract-tests.yml`** tests that tooling when it changes.
- **`whats-new.yml`** checks the What's new entries and declaration ([What's new](whats-new.md)). It is
  separate so that editing a PR body re-runs it without cancelling the test shards.
- **`docs-claims.yml`** fails a change that moves or deletes something a docs page cites. Fix the pages in a
  `grooveshop-docs` pull request from a branch of the same name, then re-run the job.
- **`issue-closed-by-pr.yml`** reopens an issue closed as completed without a merged pull request.
- **`upstream-sources.yml`** goes red weekly when something copied from a sibling service has moved on.
- **`registry-cleanup.yml`** prunes old image tags weekly.

## How the shards are balanced

pytest-split cuts the suite into contiguous blocks of equal time, so it needs each test's time on a CI
runner. Nothing is committed or refreshed by hand.

1. Each shard uploads the times of its tests. Coverage Gate merges them into the run's `test-durations`
   artifact, kept 90 days. It exists only when every shard passed.
2. **Test durations** in a later run takes the median of the newest 9 artifacts. The median, because one
   run's times mostly tell which runner was slow. Forks' artifacts never count.
3. Every shard reads that one file. Shards that split from different times would run a test twice or not at
   all.

**A test may never depend on another.** The cuts move between runs and can fall inside a file. Build what a
test needs in the test or its fixtures. What outlives a test on a shard counts too: a Meilisearch index, a
Redis key, module state.

| Case | What happens |
|---|---|
| A new test with no recorded time | It gets the average. It costs balance, not correctness |
| The GitHub API fails | The job fails and the gate is red. Re-run it |
| No run stored durations in 90 days | Every shard gets the same number of tests. A shard may pass its 18 minute limit, so raise the limit for the run that records the times again |

To change the number of shards, change the matrix and the merge step's `--shards` together
(`tests/unit/core/test_recent_test_durations.py` holds them equal). Ten keeps a slow runner inside the
limit. When one shard stays slow, look at its longest file (`--durations` in its log), not at the split.

## The PostgreSQL image

`.github/workflows/spilo-image.yml` builds the image of the production and staging databases: Zalando's
Spilo at a pinned upstream commit, since Zalando publishes no image for each PostgreSQL patch release.

- A pull request that changes the file builds and checks the image. The merge publishes
  `gro0ve/spilo-18:<PostgreSQL version>-<Spilo commit>`.
- Nothing here deploys it. Pin the tag in `grooveshop-infrastructure`, staging first.
- Keep the `postgres:` image of `ci.yml` and `infra.compose.yml` on the same version, so tests run on what
  production runs.
