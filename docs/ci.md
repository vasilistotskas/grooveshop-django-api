# CI/CD

Reference for the GitHub Actions pipelines, required branch-protection checks, PR test-skipping and release-target rules, and the API contract workflow.

GitHub Actions (`.github/workflows/ci.yml`). The workflow starts on every pull request (no `paths-ignore` on `pull_request`: GitHub leaves the required checks of a workflow it skips for its paths "Pending", which blocks the merge forever); the `push` trigger on `main` keeps its `paths-ignore`, which `release_target.sh` relies on. A first job, **Changes**, runs `.github/scripts/pr_touches_code.sh` (the ignored paths live once, in `.github/scripts/ignored_paths.sh`, pinned to `on.push.paths-ignore` by `tests/unit/core/test_release_target_ignores.py`); a docs-only pull request skips every job below that tests code, so it runs only Changes and the gate. **CI Gate** always reports and is the one check branch protection requires: green when every job it needs succeeded or was skipped for a reason (no code in the change, or a push already tested in its PR), red when one failed or was cancelled. The workflow has no `merge_group` trigger, so enabling a merge queue would leave the required gate unreported: add the trigger first. `tested_in_pr.sh` certifies a push only when the jobs that test code *succeeded* in the PR's run (a docs-only run is green with them skipped), from a list `test_release_target_ignores.py` pins to the gate's `needs`. Jobs:
0. **Already tested in its PR** — on a push to `main` of the very merge a green pull_request run tested, jobs 2-6 are skipped and release starts at once (`.github/scripts/tested_in_pr.sh` holds the rule, [below](#when-main-skips-its-tests)). Any other push runs everything. So a branch that is behind `main` may be merged as it is when its files do not overlap what landed on `main` since it branched: unless its test merge was into the tip of `main` it lands on, `main` runs the full suite before it releases. Nothing untested is released; the cost is that `main` can be red for that one run. Update the branch first when the files overlap, or when either side touched a migration, `schema.yml` or `uv.lock`. A new push cancels the superseded run of a pull request; a run on `main` is never cancelled and never waits for another. Release jobs run one at a time, each waiting its turn (`queue: max` on the job's `release` group; with GitHub's default queue of one, a newly waiting release would cancel the one waiting before it). A release job may therefore find `main` ahead of the commit it tested (`.github/scripts/release_target.sh` holds the cases): behind commits that start no run (docs-only merges, the bot's version commits) it releases from the tip; behind a later code commit it leaves the release to that commit's run, with a warning while that run is alive and a failed job when that run failed or was cancelled. Nothing is released while `main` is red.
1. **Security Scan** — Trivy filesystem scan (HIGH/CRITICAL fail the job).
2. **Code Quality** — Ruff format + lint, `ty check`, OpenAPI schema validation, and the committed `schema.yml` matching the code (structurally, via oasdiff).
3. **Migration Check** — replays a deploy: migrates at the base commit (on a pull request the test merge's first parent, on a push the previous tip of `main`), then runs the head's `makemigrations --check` and `migration_preflight`, then both django-tenants migration paths on top.
4. **Testing** — 10 duration-balanced pytest shards (pytest-split; the **Test durations** job before them writes the times they split from, see [below](#how-the-shards-are-balanced)), one xdist worker per runner vCPU, each on a copy of a database the shard builds once, against PostgreSQL 18 + Redis + Meilisearch, each uploading raw coverage data. Each also runs `npm ci` (seconds): one test reads the admin in the runner's own Chrome ([testing.md](testing.md#pages-of-the-admin-in-a-browser)).
5. **Testing (multi-tenant lane)** — `tests_mt` serially with the real tenant router and middleware; its three store schemas are migrated at the same time (`mt_store_schemas` in `tests_mt/conftest.py`).
6. **Coverage Gate** — combines the shard data and enforces `fail_under`; writes the line and branch percentages to the `coverage-figures` artifact; also merges the shards' test durations into the `test-durations` artifact, which later runs split from.
   - **Coverage figures** and **Coverage badge** (a push to `main` only): read `coverage-figures` from this run, or, when the push was already tested in its PR, from that PR run (`tested_in_pr.sh` reports its `run-id`), and draw the README badge through `.github/workflows/coverage-badge.yml`. That reusable workflow writes `coverage.svg` to the `badges` branch (only that file, with this run's `GITHUB_TOKEN`); the storefront, media-stream and the gateway call it too. No third-party service is involved: GitHub serves the file from `raw.githubusercontent.com`. Both jobs are `continue-on-error`, so a badge never turns `main` red (and so never holds up `release_target.sh`), and a badge from an older commit never replaces a newer one.
7. **Release** — python-semantic-release (run from the locked dev group) cuts the version, changelog and GitHub release on `main`; its version commit also carries the re-locked `uv.lock` (`build_command` + `assets` in `pyproject.toml`), so `main` never holds a stale lock. The Docker image workflow triggers on the published release; a manual dispatch (a branch build) takes only a pre-release `image_tag` such as `v1.2.3-mt.1`, checked before any login or push, so it can never overwrite a release's tag. Nothing is built or published to PyPI — this is a deployed application, not a library.

`.github/workflows/api-contract.yml` is separate: it calls the reusable `api-contract-check.yml`, which pairs the PR's documents with the release live in production and in staging (GitHub Deployments, recorded from the pods) and runs `api-contract/api-contract.sh`; the storefront and gateway PR checks call the same workflow. It always reports, so it is a required check; a PR that touches no contract document passes at once (`api-contract/pr-scope.sh` decides that, counting a renamed-from path as touched, and fails the check when the file list cannot be read or is shorter than the PR's `changed_files`). A storefront or gateway PR runs each environment's live Django release's own rules and oasdiff image, as the deploy gate does.

`.github/workflows/whats-new.yml` is also separate: it calls the reusable `.github/workflows/whats-new-check.yml` on every pull request (`opened`, `edited`, `synchronize`, `reopened`) and push to `main`, running `scripts/whats_new_check.py --check-prs` and (on pull requests) `scripts/whats_new_declaration.py`. Keeping it out of `ci.yml` lets an edited PR body re-run the declaration check without cancelling the main test shards, and ensures the check runs on every pull request regardless of changed paths. See `docs/whats-new.md`.

`.github/workflows/docs-claims.yml` is separate too: on every pull request it calls grooveshop-docs' reusable `claims.yml`, which fails a change that moves or deletes something a documentation page cites (a file, an admin screen). Fix the pages in a grooveshop-docs pull request from a branch of the same name, then run the job again.

## When `main` skips its tests

A `pull_request` run does not test the PR's head: it tests GitHub's test merge of the head into `main`, the commit in `github.sha`. A push to `main` is "already tested" when that merge was into the tip of `main` before the push and its tree is the pushed tree, so a branch behind `main` counts too when its test merge was into the current tip. The tree alone is not enough: **Migration Check** replays a deploy from a starting commit, on a pull request the test merge's first parent, and a replay from an older one can pass a migration the next deploy refuses. GitHub does not rebuild the test merge each time `main` moves ([changelog, 19 February 2026](https://github.blog/changelog/2026-02-19-changes-to-test-merge-commit-generation-for-pull-requests/)), and a release's version commit changes the tree like any other: both mean a full run.

**Where the tested commit comes from.** The first step of the `Already tested in its PR` job of a pull request run is named `Test merge <github.sha>`, and `tested_in_pr.sh` reads that name from the run's job list. Actions writes it before any step of the job runs. Nothing else is taken as evidence: no artifact and no log, since whatever runs in a pull request can write them, and not `refs/pull/N/merge`, which GitHub rebuilds and deletes. A pull request can change the name only by changing the workflow, and a push that changes anything under `.github/` runs in full. Someone with write access to the repository could still have another run of the same head name a commit, from a second pull request into a branch whose workflow they edited; a fork cannot.

The other refusals (the script's header is the list): the sha is not one merged PR's merge commit; the newest run of this workflow for the PR head is not a success, is a re-run, or comes from a fork; a job that tests code did not succeed in it; the commit it names is not a merge of that head into the previous tip. An API read that fails, or answers with something that is not an object id, stops the script with no output, which runs everything. `tests/unit/core/test_tested_in_pr.py` holds each refusal.

## How the shards are balanced

pytest-split cuts the suite into contiguous blocks of equal time, so it needs each test's time on a CI runner. Nothing is committed and nothing has to be refreshed:

1. Each shard records the tests it ran and uploads `test-durations-shard-<n>`. The Coverage Gate job merges them (`.github/scripts/merge_test_durations.py`) into the run's `test-durations` artifact, kept 90 days. It exists only when every shard passed.
2. The **Test durations** job of the next runs takes the 9 newest of those artifacts and writes each test's median (`.github/scripts/recent_test_durations.py`). Only runs of this repository's own branches count, never a fork's. All shards of a run read that one file: shards that split from different times would run a test twice or not at all.

**A test may never depend on another.** The cuts move from run to run and can fall inside a file, so a test can run without the tests that used to run before it, of its own file or of any other. Build what the test needs in the test or its fixtures; what outlives a test on the shard (a Meilisearch index, a Redis key, a module's state) counts too.

A test with no recorded time gets the average weight, so a new test costs balance, never correctness. When GitHub's API fails, the job fails and the gate is red: re-run it. When no run stored durations in the last 90 days, the job warns and every shard gets the same number of tests; a shard may then pass the 18 minute limit of its test step, so raise that limit for the one run that records the times again.

Until December 2026 the times were a committed `.test_durations`, refreshed by hand. It was last refreshed on 11 November and on 23 December knew 15,615 of 25,826 tests. A bot commit would have kept it fresh too, but every refresh would be a 2.5 MB change on `main` that needs the ruleset's bypass and starts a run.

**Why the median of 9 runs.** The runners differ more than the shards do: over 8 runs of 23 December the same tests took from 0.74 to 1.52 times their median, so one run's times mostly tell which machine was slow. Replaying the split over the 40 newest runs of that day gives, for the longest shard on a runner of middling speed, these minutes of tests (collection and start-up add about 1.5):

| Split from | 4 shards, middle / worst | 5 shards, middle / worst |
|---|---|---|
| the newest run | 11.9 / 14.0 | 9.9 / 11.7 |
| the median of 9 runs | 11.0 / 12.1 | 8.6 / 9.4 |

**Why ten shards.** The shards and the multi-tenant lane run side by side, so the longer of the longest shard job and the lane decides the run. Minutes measured on 24 December:

| Shards | Runs | Whole run | Longest shard job | Multi-tenant lane |
|---|---|---|---|---|
| 5 (median) | 14 | 20.9 | 19.3 | 14.6 |
| 7 | 2 | 16.7, 20.0 | 14.7, 17.6 | 14.9, 16.2 |
| 8 | 2 | 17.8, 17.7 | 16.0, 15.7 | 12.4, 12.7 |

For the length of a run seven and eight are close: the eighth takes about a minute of tests off the longest shard, and costs one more runner and its 3 to 4 minutes of building the database. What decides the number is the 18 minute limit of the test step on a slow runner, which takes about one and a half times the median. By 27 December the longest of seven took 15 to 18 minutes there, and in two runs of that evening GitHub stopped it at the limit with every test passed. On 30 December it stopped one of eight the same way: the suite then had 36,386 tests and 313 minutes of them, which is 9.8 minutes a shard at the median and 15 or more on a slow runner. Ten make it 7.8 and about 12.

To change the number of shards, change the matrix and the merge step's `--shards` in `ci.yml` together (`tests/unit/core/test_recent_test_durations.py` holds them equal). When one shard stays slow on every run, look at its longest file (`--durations` in its log), not at the split.

## The PostgreSQL image

`.github/workflows/spilo-image.yml` builds the image the production and
staging databases run: Zalando's Spilo at a pinned upstream commit, because
Zalando publishes no image for each PostgreSQL patch release. A pull request
that changes the file builds and checks the image; its merge publishes
`gro0ve/spilo-18:<PostgreSQL version>-<Spilo commit>`. Nothing here deploys
it: the tag is pinned in `grooveshop-infrastructure`, staging first. Keep the
`postgres:` image of `ci.yml` and `infra.compose.yml` on the same PostgreSQL
version, so the tests run on what production runs.
