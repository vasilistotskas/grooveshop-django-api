# What's New

Store staff see a plain-words "What's new" feed in the admin. Read this when you write an entry, declare
one in a pull request, or change how entries are checked, synced or shown.

An entry is a bilingual YAML file, `whats-new/<slug>.yaml`, in the repository that completes the change for
its users. It reaches the admin when its release is live in an environment.

## Write an entry

```yaml
kind: fixed
area: content
audience: staff
feature: blog
el:
  title: Μια νέα σειρά άρθρων αποθηκεύεται
  body: Η προσθήκη μιας νέας σειράς στο Blog έβγαζε σφάλμα. Τώρα αποθηκεύεται.
en:
  title: A new series of blog posts is saved
  body: Adding a new series to the blog ended in an error. It is saved now.
```

| Key | Required | Value |
|---|---|---|
| `kind` | yes | `new`, `improved`, `fixed` or `removed` |
| `area` | yes | The admin sidebar section (`releases.enum.Area`): `sales`, `catalog`, `customers`, `marketing`, `content`, `shipping`, `settings` or `platform` |
| `audience` | yes | The lowest role that can use the change: `staff`, `admin`, `owner`, or `platform` for the control plane |
| `feature` | yes | A `STORE_FEATURES` key, or `null` |
| `el`, `en` | yes | One `{title, body}` for each `settings.LANGUAGES` code. Plain text, title at most 80 characters, body at most 280 |
| `guide` | no | The English admin-guide path, `/admin/...` |
| `requires` | no | `<repo>#<n>` of pull requests that must be live too |

Extra keys are rejected. The schema is `whats-new/entry.schema.json`, and `whats-new/glossary.yaml` fixes the
Greek words for product terms.

- **Use the glossary.** When the English text uses a glossary term, the Greek text must use its Greek form.
- **No placeholders** (`TODO`, `TBD`, `XXX`, lorem ipsum) in a title or body.
- The file name is lower-case words joined by `-`, unique in the folder.
- `requires` may name only `grooveshop-django-api`, `grooveshop-storefront-ui-node-nuxt`,
  `grooveshop-agent-gateway` and `grooveshop-media-stream`. The publisher holds an entry until it sees that
  repository's live tag, and a workflow token cannot read the private repositories.

CI runs `scripts/whats_new_check.py` (with `--check-prs`, each `requires` must exist).

## Declare it in the pull request

A pull request titled `feat`, `fix` or `perf` has exactly one of these lines in its body, with nothing after
it. Other titles need none.

| Line | When |
|---|---|
| `What's new: whats-new/<slug>.yaml` | The entry is in this PR. The file must be among its changed files |
| `What's new: in <repo>#<number>` | The entry is in another GrooveShop PR |
| `What's new: none` | Store staff will not notice the change |

A PR that adds several entries declares one of them. `scripts/whats_new_declaration.py` checks the line.

## The reusable workflow

`.github/workflows/whats-new-check.yml` checks out the calling repository and this one's `scripts/` and
`whats-new/`, runs the entry check, and on pull requests the declaration check. This repository runs it from
`whats-new.yml` on every pull request and push to `main`. The others call it pinned to a commit SHA:

```yaml
permissions:
  contents: read
  pull-requests: read

jobs:
  whats-new:
    uses: vasilistotskas/grooveshop-django-api/.github/workflows/whats-new-check.yml@<commit-sha>
```

`.coderabbit.yaml` has review instructions for `whats-new/**`.

## How an entry reaches the admin

1. The deployment recorder (`grooveshop-infrastructure`) sends the full desired state of one environment to
   `PUT /api/v1/internal/releases/sync`.
2. Django validates every entry, then in one transaction upserts `Release` and `WhatsNewEntry` rows.
3. An entry absent from the batch is withdrawn.

| The entry in a sync | Result |
|---|---|
| New `id` (`<service>/<slug>`) | Created, `published_at` is now, linked to its service's release |
| Known `id` | Fields and translations updated. `published_at` and release stay |
| Missing | `withdrawn_at` set once |
| Back again | `withdrawn_at` cleared, `published_at` stays |

- The first invalid entry answers `422 {detail, code: "invalid_entry", entry}` and nothing is applied.
  Success is `204`.
- `X-Internal-Token` must equal `RELEASES_SYNC_SECRET`. A wrong or missing token, or an empty secret, answers
  `404`, so the route does not show itself. It is not in `schema.yml`.
- On `production` and `staging` the body's `environment` must match `SYSTEM_ENV`. `dev` and `ci` accept
  either.
- `InternalRoutesMiddleware` (`src/tenant/internal.py`) serves the route before tenant resolution.

## Who sees an entry

`releases.visibility` is the one predicate: `visible_entries(request)` and `unread_count(request)`. The
admin page, the header badge and the editor all use it. An entry shows when:

- it is not withdrawn and belongs to this deployment's environment;
- its `audience` is at or below the user's role in the store (`STAFF < ADMIN < OWNER`). `platform` entries
  show only to a platform superuser in the control plane;
- on a store host, its `feature` is empty, live, or switched off by a setting the user may change
  (`store_features(request).shows(..., kind=Kind.SETUP)`).

An entry is unread when `published_at` is after `UserAccount.whats_new_seen_at`. Existing accounts got the
time of that column's migration, and a new account starts with nothing unread.

## The admin page

`/admin/whats-new/` is in the store admin and the platform control plane (`src/admin/whats_new.py`).

- The header button shows the unread count when it is above 0.
- The **What's new** tab lists unread entries by area. The **Changelog** tab lists every visible entry by
  month.
- A "Read the guide" link goes to `DOCS_URL` plus `/el` for a Greek reader plus `guide`. It is hidden when
  either is empty.
- Text follows the reader's admin language, not the store's languages.
- Opening the page marks as read only what it read, and only for you. An entry synced meanwhile stays
  unread.

## The editor's badge

`GET /api/v1/whats-new/summary` (`getWhatsNewSummary`) answers `{unread, url}`, where `url` is the What's new
page on the store's API host. The permissions are those of the builder's staff endpoints, and
`BUILDER_SESSION_EXTRA_ROUTES` lets a builder session token call it.

## Source

| File | What it does |
|---|---|
| `src/releases/schema.py` | Builds `entry.schema.json`. Write it with `uv run python manage.py whats_new_schema`; `tests/unit/releases/test_schema.py` fails when it is stale |
| `src/releases/models.py` | `Release`, `WhatsNewEntry`, in `public` (`SHARED_APPS`) |
| `src/releases/sync.py` | The sync |
| `src/releases/visibility.py` | The one predicate |
| `src/releases/views.py` | The sync and summary views |
| `src/admin/whats_new.py`, `src/core/templates/admin/` | The page and header button |
