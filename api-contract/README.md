# API contract

The rule that decides whether this API and its consumers can be live at the same
time, and the tooling that runs it. The consumers are the storefront, its allauth
parsers and the agent gateway. Read it when the API contract check fails, or
before you remove, loosen or add to a response.

Django defines the API, so the rule lives here, next to `schema.yml` and
`allauth-schema.yml`.

| File | What it is |
|---|---|
| `api-contract.sh` | The single script. `deploy ...` is what the deploy gate in `grooveshop-infrastructure` runs; `pr KIND ROOT ENVIRONMENT...` is what a pull request check runs; `compare CONSUMER DJANGO [LEVELS]` pairs two documents by hand or in a test. Always inside the pinned oasdiff image. |
| `storefront-levels.txt` | oasdiff severity overrides for the storefront pairing. |
| `ignore.txt` | Breaks accepted on purpose, one line each, with an `until` release. |
| `check-ignore.py` | Fails an entry whose `until` release is live in production, so overrides cannot pile up. |
| `live_state.py` | Reads what is live per environment from GitHub Deployments. |
| `services.txt` | The repositories, named once. |
| `allauth-required.txt` | `true` once the storefront commits `openapi/allauth-schema.yml`: a missing allauth document then fails the check instead of being reported as not checked. |
| `watched.txt` | The files whose change makes a pull request check run. |
| `pr-scope.sh` | Reads a pull request's files (renamed-from paths included) and says whether a watched one changed. It refuses, instead of answering "not relevant", when a read fails or GitHub listed fewer files than the pull request changed (the endpoint stops at 3,000). |
| `oasdiff-image.txt` | The oasdiff image, by tag and digest. The single pin; the deploy gate's literal image in `grooveshop-infrastructure` must equal it. Every run takes the image from the directory of the rules it runs: a Django pull request its own, a storefront or gateway pull request the one in each live release, as the deploy gate does. |
| `tests/` | Unit tests; `compare.sh`, which pairs the documents in `tests/fixtures/` (no network); `fetching.sh`, which reads a release's files from a server that refuses some (no network); and `replay.sh`, which replays a recorded deadlock (a required field and an enum value in one change) against the real released documents. |

The replay uses the four compressed schemas in `tests/releases/` for both
the pull request checkout and the live side. Each is the exact Git blob at
the tag in its filename, compressed with `gzip -n -9` (Django's `schema.yml`
or the storefront's `openapi/schema.yml`). With the pinned image already
present, the only HTTP requests go to a local test server. It answers 404
for the absent allauth and gateway documents of those releases.

## What is live

The cluster reconciler records each service release that finished rolling out
as a GitHub Deployment of the service's own repository (`environment`
`production` or `staging`, `ref` the release tag, status `success`).
`live_state.py` takes the newest success per environment, plus any newer
deployment still rolling out. A rollback is a newer deployment of the older
tag. No record fails the check: it never passes on an unanswered question.

### When the recorder stops

The records carry no age. If the recorder stops, the last `success` record
of each environment stays readable and the checks keep passing or failing
against that last recorded release: a stalled recorder can neither block
every pull request nor silently turn them all green. Only two things fail
closed (exit 1, "cannot say what is live"): an environment with no
successful record at all, and GitHub's API not answering. What a stopped
recorder can do is let a check run against a release that has since been
replaced; the deploy gate still checks the real pods, and
`GrooveShopDeploymentRecordsStale` fires. The runbook is "Recorder stalled"
in `grooveshop-infrastructure/docs/deploying.md`.

## The direction of a verdict

`oasdiff breaking CONSUMER DJANGO` reports what in Django breaks a client of
the consumer's document.

- A Django pull request is checked against the storefront and gateway live
  in production and in staging. A removal, loosening, new enum value or new
  success status ships consumer first.
- A storefront or gateway pull request is checked against the Django live
  in production and staging. A new requirement ships Django first.

A pull request that is wrong in either direction cannot merge; it has to be
split. A change that has both kinds (a required field and an enum value) can
never pass in one piece.

## How a pairing is compared

Every pairing runs `oasdiff breaking --flatten-allof` once, with the consumer's
levels, and fails on an error. drf-spectacular wraps every nested serializer in
an `allOf`, and unflattened oasdiff reports a required property removed inside
one only as a warning. Flattening is also what lets the two sides differ in
shape: the gateway's contract, generated from Go types, has no `allOf`, and a
consumer generated before Django wrapped a field has a plain `$ref` where Django
now has `allOf`.

A levels file that cannot be read fails the check instead of falling back to
oasdiff's defaults.

The gate reads tagged files from GitHub's [Contents API](https://docs.github.com/en/rest/repos/contents#get-repository-content)
with `Accept: application/vnd.github.raw+json`. This returns the file itself
even above 1 MB (both main schemas exceed that). Files over 100 MB are
unsupported. Successful reads are reused within the run.

The workflow passes its read-only run token as `GH_TOKEN` to the container.
The script accepts `GITHUB_TOKEN` or `GH_TOKEN`. Without either, including in
the PreSync Job, it reads the public repositories anonymously. GitHub's
[primary limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)
are 60 requests per hour per source IP anonymously, 1,000 per hour per
repository with the Actions token and normally 5,000 per hour per user
with a personal token. A rate limit or unavailable API leaves the gate
without a verdict and blocks the merge or deploy.

The pauses between attempts are 5, 15, 30 and 60 seconds. One list serves the
whole run, so the waits fit the deploy gate Job's `activeDeadlineSeconds`. A 4xx
ends the attempts for that read immediately. Only a 404 means the file is
absent. A gateway release without a contract is reported as unchecked. The gate
asks for its levels only after receiving the contract, and then requires them.

## Moving the oasdiff pin

Take the newest stable release, by tag and digest. `tests/compare.sh`, `tests/replay.sh` and the live pairings must pass on
it. A new finding on a live pairing is a document to correct at its cause, or a
level to set in that consumer's levels file with the reason. A consumer that has
to change first ships before this pin moves, because its document and levels are
read at its live tag. The deploy gate's copy of the image in
`grooveshop-infrastructure` moves in the commit that deploys the Django release
holding the new pin.

## An accepted break

Only a break with no safe order is accepted, in one of the cases below.
Add the line oasdiff printed to `ignore.txt` in the pull request that makes
the change:

```text
<date> until <service> <vX.Y.Z> | <reason and who decided> | <oasdiff line>
```

`until` is the first release of that consumer that no longer needs it. Once
production runs it, `check-ignore.py` fails the line, and deleting it is
proved safe by the same check.

**A route nothing calls.** No consumer sends a request to it, so no order
can break one.

**A status the server always sent and the schema never declared.** A `204` on
a delete, or a `202` where the schema declared a `200` the view never answered.
No order passes the gate: Django first adds a success status (an error in
`storefront-levels.txt`), storefront first has to drop one its document does
not declare yet. The pull request must show that the response judge
(`tests/response_contract.py`) receives that status in the suite, that the
schema declared none such, and that the live consumers' routes never read the
status or the body (or read a body of the same shape).

**A success body the consumers stopped reading, replaced by a `204`.** An
action stops sending a body that no consumer uses, such as the whole post or
product that counting a view returned. The consumers stop reading it
first, and that release reaches production, as for a removed field. Even so
no order passes the gate: their documents are generated from this schema, so
they cannot declare the `204` before Django does, and Django first adds a
success status and removes one. The pull request must show, with the release,
that the live consumers' routes no longer read the status or the body, and
that the response judge receives the `204` in the suite.

**A refusal with a body of its own.** An action answers a status it already
declares (a `400`) with one more body, which adds fields to `detail` and
`code`, such as the `limit` of a full cart. The consumers' documents are
generated from this schema, so they cannot declare it first, and Django first
adds a shape they do not list. The pull request must show that the live
consumers' routes hand a refusal on or read only `detail` and `code`, and
`until` names the consumer's release that brings the new types.

**A declaration that never matched the body.** The schema declared a response
field the server never sent (a comment's parent author declared as the full
account while the body carried the public author). The consumer generates its
checks from that document, so it requires something no response ever had. The
pull request must show all of this:

- The body is unchanged: a test that validates real responses against the
  schema fails before the declaration is corrected and passes after, and a
  real response compared before and after is identical.
- Every order is refused by the gate, the consumer-first one included. The
  consumer regenerates its checks from this document, so it can only stop
  requiring the field once Django no longer declares it. A transitional
  declaration that offers both shapes is refused as well
  (`response-property-one-of-added`) and publishes a shape the server never
  sends.
- The fields the consumer requires must never be sent (another reader's
  private data, say), so splitting the change cannot satisfy it.

`until` then names the consumer release regenerated from the corrected
document.

**A request field every live consumer already sends becomes required.**
The storefront's document is generated from this schema, so it declares
the field optional until Django requires it, and no order of releases
satisfies the check. The pull request must show, with file and line, that
the storefront and the gateway live in production and in staging send the
field on every request to the route (as for a required
`expectedTotal`). `until` names the storefront's next release, which
regenerates from this document.

A break that only exists because a consumer requires something Django does not
provide yet is never accepted: split the change. The two differ in time. "Not
yet" is something Django will send once its side lands, so the change is split
by order: Django ships the field first, then the consumer that requires it (a
new requirement ships Django first, as above). "Must never" is something Django does
not send and will not, so no order and no split can meet it; only a corrected
document can.

## Run it locally

```bash
python3 -I -m unittest discover -s api-contract/tests   # unit tests
bash api-contract/tests/compare.sh                      # fixture pairings (docker, no network)
bash api-contract/tests/fetching.sh                     # a file server that is down (docker, no network)
bash api-contract/tests/replay.sh                       # recorded deadlock replay (docker, no external network)
```

Two documents by hand, in the pinned image (the consumer's first):

```bash
docker run --rm -v "$PWD:/w" -w /w --entrypoint /bin/sh "$(cat api-contract/oasdiff-image.txt)"   api-contract/api-contract.sh compare consumer.yml schema.yml
```
