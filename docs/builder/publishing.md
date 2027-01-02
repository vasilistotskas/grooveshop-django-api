# Page builder: writes, releases, the API, previews and scheduled publishing

This page covers how a page builder document is saved, released and shown before release. Read it
before changing a write, a route under `/api/v1/builder/`, what an AI app may do, previews,
presence or scheduled publishing.

## Writes

`src/builder/services/` is the only writer. Each write checks the permission, then reads the
catalogue, then writes: `access.py` (permissions), `review.py` (catalogue and preview), `drafts.py`
(the draft and its versions), `releases.py` (which release is current), `publishing.py` (releases) and
`pages.py` (page delete).

| Function | What it does |
|---|---|
| `save_draft` | Saves against an `If-Match` revision (`0` creates). Saving what is stored changes nothing. A new page with no address of its own is `page_address_not_served`, and past `BUILDER_MAX_PAGES` is `too_many_pages` |
| `create_checkpoint` | A named save. The same content is the same version |
| `restore_version` | Puts a version back as the draft and records a `restore` version naming it, unless the newest version already holds that content |
| `discard_draft` | Makes the draft the published version |
| `publish` | Validates every named draft and releases them together |
| `publish_version` | Releases one stored version of one key, leaving every other document and the draft alone |
| `rollback` | Releases an older release's map again |
| `delete_page` | Deletes a page |

- A stale revision is `409 revision_conflict`, with `currentRevision`, `updatedBy`, `updatedAt` and
  `agent`.
- Restore and discard add the page's anchor to a version stored before the page had one
  ([`anchors.md`](anchors.md)). Neither validates it, but both refuse a version holding a block the
  storefront no longer has (`unknown_block_type`).
- Checkpoints and restores that no release or pending schedule points at are pruned beyond
  `BUILDER_UNRELEASED_CHECKPOINTS_KEPT`, and an AI's own beyond
  `BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT` (20 each).

### Publishing

`publish` checks the reviewed revisions, validates every draft with its references, and reports every
problem with its `document`. Then it creates the versions and one release in one transaction, under a
per-store advisory lock for the release number. Nothing changed is `nothing_to_publish`.

`publish_version` does not validate the version again. It checks what can have changed since:

- its references (`reference_not_found`) and its forms;
- its page's anchor (`anchor_missing`) and its blocks (`unknown_block_type`).

The document counts as published only if its draft is exactly that version. An already published
version is `nothing_to_publish`.

**What the person reviewed is what goes out.** `publish`, `schedule_publish` and
`preview_links.create` take `revisions`: each document's `draftRevision` as its person saw it. It is
checked under the row locks first (`drafts.check_reviewed`).

- A draft that moved since, such as by an AI app's save, is `409 revision_conflict`, so the editor
  reloads and the person sees the change first.
- `revisions` must name exactly the documents (`400 revisions_mismatch`).
- The keys travel as written, because camel-casing would read `page:sale2026` as `page:sale_2026`.

### Rollback and retired blocks

`rollback` repoints every document whose version differs from the served one. It is refused as a whole
when a version it would bring back lacks its page's anchor (`anchor_missing`) or holds a block the
storefront no longer has (`unknown_block_type`), because that page would be empty. The refusal names each
document that stops it, and the others can go back one at a time with `publish_version`, as can these
to a version with only blocks the storefront has. Rolling back to the current release is
`nothing_to_publish`.

To retire a block:

1. Check that no draft, published page, waiting publish or share link of any store holds it.
2. Make this service's release whose pinned block lists lack it live **before** the storefront without
   it. The pinned lists decide which stored copies are asked about. A storefront ahead of them would
   let an old version with the block be released.
3. Publish nothing while that storefront rolls out. The old one still offers the block until it serves,
   and a process may judge by its answer for `BUILDER_CATALOGUE_REVALIDATE_SECONDS` after.
4. Check as in step 1 again. A page that holds the block shows nothing in its place. Publish a version
   without it.

### Deleting a page

`delete_page` needs `builder.delete_builderdocument` and `If-Match`. Only a page can be deleted
(`not_a_page`). A released page leaves the store with a new release. A page that another released
document links to is `page_in_use`, with `params.documents` listing the linking keys (sorted,
comma-separated) for the client to name.

## What a release moves

- `BuilderRelease` invalidates the `builder` cache surface (`src/builder/cache_surfaces.py`): the
  storefront's `builderChrome` handler, its cached `builderPageDocument`, `builderDataTargets` and
  `builderDataMedia` functions, and every cached route. It invalidates the tenant config, so the
  Cloudflare edge purge follows.
- `src/tenant/signals.py: bump_generation_on_builder_release` moves `Tenant.cache_generation` in the
  release's transaction.
- `BuilderPageText` is rebuilt and changed pages are queued for Meilisearch ([`brain.md`](brain.md)).

A draft save or checkpoint purges nothing, because no public read touches a draft.

## The API

All routes are under `/api/v1/builder/`. Bodies are camelCase, **except a document's own content**
(`draft`, `i18n`, `data`, `theme`, `groups`, `page`, `versions`). Its keys are the storefront's and
travel untouched (`src/builder/rendering.py`).

### Staff routes

They need `StoreStaffModelPermissions`, with a person's credentials (the editor's `StaffBearer` session,
a staff API token or the admin session) or an AI app's staff token ("AI apps" below). `builder` is in
`STORE_SETTINGS_APP_LABELS` and `STAFF_READ_ONLY_APP_LABELS`: `ADMIN` and `OWNER` edit and publish,
`STAFF` only look.

| Route | What it does |
|---|---|
| `GET documents` (`?kind=theme\|group\|template\|page`, else `400 invalid_kind`) | List |
| `GET documents/<key>` | The draft, `draftRevision` and `ETag` |
| `PUT documents/<key>/draft` | Autosave, `If-Match` required (`428 precondition_required`) |
| `DELETE documents/<key>` | Delete a page, `If-Match` required |
| `POST documents/<key>/discard`, `.../checkpoint` | Discard the draft, or name a save |
| `GET documents/<key>/versions`, `.../versions/<n>` | History and one version |
| `POST documents/<key>/versions/<n>/restore` | Restore as draft |
| `POST documents/<key>/versions/<n>/publish` `{note}` | Release that version alone. It is a release, not a rollback (`rolledBackFrom` is empty) |
| `POST publish` `{documents, revisions: {key: draftRevision}, note}` | Publish |
| `POST publish/check` `{documents}` | What a publish would do, writing nothing |
| `POST rollback` `{release, note}` | Roll back |
| `GET releases` | Each release's `versions` (`{key: version id}`) and `documents: [{key, versionNumber, changed}]` |

`publish/check` answers `{ok, changed: [key], problems: [{document, path, code, message, params?}]}`.
`changed` are documents whose draft differs from the released version by content, so editing back to
the released text is no change. With none it reports `nothing_to_publish`. It takes no lock. An unknown
document is `404` and no catalogue is `503`.

### Public reads

All are `AllowAny`. None reads a draft or calls the storefront.

| Route | What it answers |
|---|---|
| `GET published/<page_key>?locale=` | `{release, locale, theme, groups: {name: doc}, page: doc, embeddedVideos}` from the current release, resolved for the locale. `page` is the page of that key, else the template of that name, else `404 page_not_published` |
| `GET published?locale=` | `{release, locale, theme, groups, pages, embeddedVideos}`: what every page needs and none owns. `pages` lists each `page:` and `template:` document as `{key, kind, updatedAt}` (the key suffix, and when its version was made, for the sitemap). With no release: `release: 0`, `theme: null`, `groups: {}`, `pages: []` and `embeddedVideos: []`, not a `404` |
| `GET link-targets?product=1,2&category=3&blogPost=4&blogCategory=5` | `{kind: {id: slug}}`, what the storefront resolves link references with |

- Resolving merges the overlay, drops disabled nodes with their children and removes `disabled`.
- A page is cached under `builder:<schema>:r<release id>:<page_key>:<locale>`, the index under
  `builder:<schema>:r<release id>:chrome:<locale>`. Both are immutable per release and never purged.
  The key holds the release's primary key, not its number, because a number can come back after a
  store's builder data is deleted and reseeded, and would serve old content.
- The current release id is kept under the store's cache generation, so a warm read touches no database.
- `link-targets` uses one query per kind. A missing, inactive or unpublished id is absent, by the rules
  a publish checks references with. At most `BUILDER_LINK_TARGETS_MAX_IDS` (100) ids per kind, and
  anything else is `400 invalid_link_targets` with `param`.

### Every refusal is declared

An operation declares every status it can answer, with its body, so the storefront needs no schema of
its own for a refusal.

| Status | Body |
|---|---|
| `400` | `ApiValidationError`, `ApiError`, or `BuilderDocumentInvalidError` (`errors: PublishProblem[]`) where a document, schedule time, preview or presence list is checked |
| `404`, `428`, `503` | `{detail, code}` |
| `403 agent_cannot_publish` | `{detail, code}`, on every operation an AI app is refused |
| `403 agent_cannot_change_media` | `{detail, code}`, on media writes ([`media.md`](media.md)) |
| `409 revision_conflict` | `BuilderRevisionConflict {code, currentRevision, updatedBy, updatedAt, agent}` on every operation that takes `If-Match` |
| `409 media_in_use` | `BuilderMediaInUse {code, usedBy}` on deleting an asset |
| Other `409`, such as `schedule_not_pending` | `{detail, code}` |

A publish, schedule or share refused for a moved draft answers the revision-conflict body under a plain
`409` declaration. Declaring the richer shape there would add a `code` value the live storefront does not
know, which the contract gate refuses.

`tests/response_contract.py` holds every request a test makes to these routes to the schema. An unknown
path, an undeclared status (other than `401` and `403`) or a JSON body that does not fit fails the test.

## AI apps

A store's admin or owner can connect an AI app (Claude, ChatGPT) to the store's staff MCP server, which
edits drafts ([`api-staff-identity.md`](../api-staff-identity.md), "AI apps"). It calls these routes with
its own token, never the person's session. It reads, edits drafts, checks a publish and shares a
short-lived preview. **It never publishes.**

### What it needs

- The store's `staff_ai_access` switch, else `404`.
- A scope whose role permission its person holds. `agent.staff_auth.AgentBuilderAccess` is first in every
  staff view's permissions, the media library's included.

| Method | Scope needed |
|---|---|
| Read (`GET`, `HEAD`, `OPTIONS`) | `admin:builder:read` (`builder.view_builderdocument`, every role) or `admin:builder:write` |
| Anything else | `admin:builder:write` (`builder.change_builderdocument`, `ADMIN` and `OWNER`) |

So a `STAFF` member's app reads and gets `403` on every write. The role is read without `has_perm`'s
superuser shortcut. A token issued to no app is refused (`401`), because it would count as a person.

### What it can and cannot do

- It reads everything a staff route answers, plus `GET catalogue`. It may only read the media library.
- `access.require_permission` refuses it the publish and delete permissions
  (`AGENT_REFUSED_PERMISSIONS`) with `403 agent_cannot_publish` before anything is read. That covers
  publish, publish a version, rollback, deleting a page and every schedule write.
- `publish/check` stays open, with the change permission.
- Presence, the live preview and share links stay open. A link shows drafts only to whoever the person
  gives it to. An app's link opens for `BUILDER_AGENT_PREVIEW_LINK_TTL_SECONDS` and carries `agent`.

### Every write is credited and can be undone

- A save, restore or discard first freezes the draft it replaces as a `checkpoint` (`_keep_before_ai`),
  unless the newest version holds it. It is credited to the person who saved that draft. Every AI write
  leaves a version equal to the draft, so a draft no version holds was saved by a person.
- The write itself is then a version: a save a `checkpoint`, a restore a `restore`, a discard a `restore`
  of the published version (a `checkpoint` of the empty document when nothing is published).
- These carry `agent`, the app's name, with the person as `created_by_staff_id`, and one write can make two
  versions. `GET .../versions` answers `agent` (`null` for a person), so history can say "AI via <agent>".
- `BuilderDocument.updated_by_agent` names the app that last saved the draft, so document responses and
  conflict bodies carry `agent` too. A person's save clears it.
- An app's versions are pruned apart from a person's, so its many small edits never push out a person's
  saves.

### What the check costs

The frozen draft is validated against the current catalogue, so an app's restore and discard fetch the
catalogue too. A person's fetch it only when the stored version lacks its page's anchor or holds a block
suspected retired.

A stored draft that no longer validates refuses the app's write (`400 invalid_document`) until a person
fixes it. A draft that lacks only its page's anchor is frozen with the anchor and refuses nothing. It is
never frozen unvalidated, because a person publishes a version without validating it again, and its
`refs` drive that publish's reference check.

## The editor's assistant

The editor's AI assistant runs in the agent gateway with the store's AI profile. It proposes changes and
writes nothing. The person keeps a change in the editor, which saves it at once with
`PUT documents/<key>/draft {draft, i18n, assistant: true}` on the editor's session.

- It is the person's write: their role and `If-Match` decide, as for any save. The flag only adds a
  version and a label.
- The draft it replaces is frozen first, and the save is a `checkpoint` version with `assistant` set and no
  `agent`. `GET .../versions` answers `assistant`, so history can go back to before it. These versions are
  pruned with the AI apps'.
- An AI app that sends the flag is refused (`400 assistant_not_for_apps`).
- The keep validates like an app's write, so a stored draft that no longer validates refuses it ("What the
  check costs"). The editor saves the person's pending edit first, so the kept copy has the same problems.
- `GET builder/assistant` (`src/builder/assistant.py`) answers `{available, settingsUrl, budget: {exhausted,
  resetsAt}}` for the panel. `settingsUrl`, the admin page of the AI profile, is `null` unless the person
  may change the store (`tenant.change_tenant`: `ADMIN`, `OWNER`). The gateway checks the profile and
  budget again on every ask.
- The gateway runs the assistant only for an editor whose `StaffBearer` token `GET builder/staff-session`
  accepts. It reports tokens as `AIFeature.builder`, held to the store's monthly budget with the chat's
  (`src/tenant/ai_usage.py`).

## The live preview

`POST builder/preview/resolve` (`services/review.py: preview`, `published.py: preview`) answers what the
public read would answer if the editor's unsaved copies were released now.

```json
{"pageKey": "about", "locale": "en",
 "documents": {"page:about": {"draft": {...}, "i18n": {...}}}}
```

- The answer has the shape of `GET published/<pageKey>`. Each copy replaces the release's document of the
  same key (`theme`, `group:<n>`, `template:<n>`, `page:<n>`; a page before a template of the same name).
  The rest is the release's, and a store with no release answers `release: 0`. A copy has `version: 0`.
- `published.assemble` builds both, so preview and public read cannot differ. A test sends the stored
  drafts and compares.
- Each copy is validated like a draft save (`400 invalid_document`, every problem with its `document`).
  References are not checked. At most `BUILDER_PREVIEW_MAX_DOCUMENTS` (10) copies
  (`too_many_documents`).
- A page that neither a copy nor the release has is `404 page_not_published`. An unserved `locale` falls
  back to the store's default.
- Nothing is stored or cached (`private, no-store`). Every role may call it, `STAFF` too. Its map of
  document keys is not camel-cased (`PreviewJSONParser`).

## The editor's link pickers

Staff routes, so every role may look (`src/builder/link_picker.py`). They apply the existence rule of the
publish check and `link-targets` (`references.VISIBLE`). The storefront composes each path from the slug.

- `GET link-search?q=&kinds=&locale=` answers `{results: [{kind, id, label, slug, active}]}`.
  - `kinds` is comma-separated: `product`, `category`, `blogPost`, `blogCategory`, `page`, `contentPage`,
    and `topic` when named (it has no page to link to). Omitted means what a link may point at. An unknown
    one is `400 invalid_link_search`.
  - Results are grouped by kind in that order and sorted by label, at most `BUILDER_LINK_SEARCH_LIMIT`
    (20) per kind. `q` matches the label, the slug and a product's id. Below
    `BUILDER_LINK_SEARCH_MIN_CHARS` (2) the list is empty.
  - Only linkable targets are offered, so `active` is always true. `id` is a number for the catalogue kinds
    and `topic`, else the key or slug. A `page` has `source`: `page` for a store page, `template` for a
    fixed page type. A page is labelled with its SEO title in `locale`, else the default, else its key.
- `GET link-labels?product=1,2&category=&blogPost=&blogCategory=&page=&contentPage=&topic=&locale=` answers
  `{kind: {id: {label, active}}}` so a stored reference shows its name.
  - An inactive or unpublished record keeps its `label` with `active: false`. An unknown id is
    `{label: null, active: false}`. A `page` entry also has `source`; a key that is both a store page and
    a fixed page type is answered as the page, as the public read does.
  - At most `BUILDER_LINK_TARGETS_MAX_IDS` per kind, else `400 invalid_link_targets` with `param`. The ids
    are answer keys and are not camel-cased (`LinkLabelsRenderer`).

Both cost one query per kind. A search or label request that involves pages is
`503 storefront_unavailable` while the storefront does not answer.

## Share-preview links

`src/builder/preview_links.py`, `BuilderPreviewLink`. A store shows unpublished work to someone without
an account.

| Route | What it does |
|---|---|
| `POST preview-links` `{documents, revisions, note?}` | Change permission (`ADMIN`, `OWNER`). Answers `{token, id, documents, note, createdBy, agent, createdAt, expiresAt}` |
| `GET preview-links` | The open links, without tokens. `STAFF` may list |
| `DELETE preview-links/<id>` | Revoke at once (change permission) |
| `GET preview/<token>/<pageKey>?locale=` | Public. The shared page |

- Creating validates the drafts like a draft save (references unchecked) and **freezes** them in the link.
  No `BuilderVersion` is made, so numbering and retention are untouched.
- The token has 256 random bits and is in this answer only. The database holds its SHA-256.
- A link lives `BUILDER_PREVIEW_LINK_TTL_SECONDS` (7 days). Errors: `nothing_to_share`,
  `too_many_documents` (over `BUILDER_PREVIEW_MAX_DOCUMENTS`) and `too_many_preview_links`
  (`BUILDER_MAX_PREVIEW_LINKS`, 50).
- An AI app's link lives `BUILDER_AGENT_PREVIEW_LINK_TTL_SECONDS` (1 hour), carries `agent`, and has its own
  limit (`BUILDER_MAX_AGENT_PREVIEW_LINKS`, 5). An app revokes only links it made for its person, matched on
  its OAuth client id (`agent_client_id`), which a rename keeps and a namesake app does not share.
- The shared page is the frozen documents over the current release, through the same code as the live
  preview. Later edits and publishes do not change what was shared.
- An unknown, revoked or expired token is `404 preview_link_expired`. A page that neither the link nor the
  release has is `404 page_not_published`.
- The answer is `private, no-store` and `noindex, nofollow`. The edge's storefront-pages rule already
  excludes `/api`. The storefront page that renders a shared preview must answer `private, no-store` too,
  because that rule caches anything else an origin marks cacheable
  (`grooveshop-infrastructure/docs/cloudflare-zone-settings.md`).
- It shows nothing the published read does not, apart from the shared drafts. It has no store data, and
  only staff see who shared a link.
- `builder.tasks.purge_expired_preview_links` runs daily for every store, suspended ones included, and
  deletes expired links with their drafts. The staging anonymiser deletes the table, because a link is a
  credential.

## Presence

`POST builder/presence {documents}` is the editor's heartbeat, `DELETE builder/presence` its sign-out
(`src/builder/presence.py`). It is a hint, not a lock: `If-Match` still decides a save. Every role may call
it, so a `STAFF` member's read-only editor is seen too.

- The heartbeat sends the full list of open documents. Ones left out are released.
- The answer is `{documents: {key: [{id, name, since, agent}]}}`: who else sent a heartbeat or wrote a
  draft, oldest first, without the caller. The caller's own AI apps are listed.
- It is kept in the cache per schema, never in the database. People and AI apps have separate keys, so an
  app never closes a person's open documents and signing out never clears an app's record.
- A person's record lasts `BUILDER_PRESENCE_TTL_SECONDS` (45) from a heartbeat. An app's record lasts
  `BUILDER_AGENT_PRESENCE_TTL_SECONDS` (180). It is written after a successful save, restore or discard, or
  a heartbeat. A cache error there is logged and never fails the save.
- `since` survives repeated heartbeats and writes, and restarts after a lapse.
- A bad key is `400 invalid_document` (`invalid_key`) and more than `BUILDER_PRESENCE_MAX_DOCUMENTS` (20) is
  `too_many_documents`. A refused request changes nothing.

## The catalogue

`GET catalogue` (`views/catalogue.py`, `review.offered_catalogue`, every role) is what an AI app writes
blocks with: `{catalogue, limits, languages}`. No catalogue is `503 storefront_unavailable`.

- `catalogue` is the storefront's answer for this store, as served (not camel-cased), the one every save
  is validated against. Its schema declares only `hash` and `blocks`, because block shapes are the
  storefront's. In the short form it carries `$defs` and `childGroups`
  ([`documents.md`](documents.md)).
- Blocks whose store feature is off or unknown are left out, since a save would refuse them
  (`feature_disabled`, `unknown_feature`). A `childGroups` group may still name one, and the reader takes
  a type not in `blocks` as one this store lacks.
- `limits` are `{maxSectionsPerDocument, maxBlocksPerNode, maxDepth, maxDocumentBytes}` from
  `BUILDER_MAX_SECTIONS_PER_DOCUMENT`, `BUILDER_MAX_BLOCKS_PER_NODE`, `BUILDER_MAX_DEPTH` and
  `BUILDER_MAX_DOCUMENT_BYTES`. A block's own `limits` only tighten them.
- `languages` is `{base, overlays, served}`. Settings are written in `base`
  (`PARLER_DEFAULT_LANGUAGE_CODE`). `i18n` holds the other platform languages (`overlays`), whatever the
  store's default. `served` is what the store serves. Write every text in `base` and in each served
  overlay. Unserved overlays may stay empty.

## Which features are on, and where to turn one on

`GET features` (`src/builder/features.py`, every role) answers `{features: {<name>: {on, turnOnUrl}}}` for
every feature of `src/tenant/features.py: STORE_FEATURES`. The editor uses it to mark a block whose feature
is off and offer "Turn on". It reads what the admin reads (`admin.features`), so it cannot disagree with
the `404` gates or the sidebar.

- `on`: the plan flag and every setting the feature needs are on.
- `turnOnUrl`: the store admin's page of the first setting that is off, on the store's API host. It is
  `null` when the feature is on, when the plan keeps it off (only the platform changes that), or when the
  role lacks `extra_settings.change_setting` (`ADMIN` and `OWNER` hold it).
- A feature with several settings offers the first off one in table order. The cart needs the catalogue
  first.

## Scheduled publishing

`src/builder/scheduling.py`, `src/builder/tasks.py`, `BuilderScheduledPublish`.

### Creating a schedule

`POST schedules` `{documents, revisions, scheduledFor, note}` runs a publish's checks **now** and
**freezes** the drafts as versions held by the schedule. What goes live is what was checked, whatever is
edited meanwhile. A pending schedule protects its versions from pruning.

`scheduledFor` is ISO 8601. Without an offset it is read in `settings.TIME_ZONE` (`Europe/Athens`).
Refusals: `schedule_in_the_past`, `schedule_too_far` (`BUILDER_SCHEDULE_MAX_DAYS`, 365),
`invalid_schedule_time`, `too_many_schedules` (`BUILDER_MAX_PENDING_SCHEDULES`, 20) and
`nothing_to_publish`.

`GET schedules` (`?status=pending|published|cancelled|failed`) lists them. `PATCH schedules/<id>`
`{scheduledFor}` moves one and `DELETE` cancels it (it stays listed). Once it ran or was cancelled, both
are `409 schedule_not_pending`.

### Running

`builder.tasks.run_due_publishes` runs every minute for each store (beat entry `run-due-builder-publishes`).

- Each due schedule is one transaction under the store's release lock with `select_for_update`. A retry,
  an overlapping sweep or a second worker finds it spent.
- References, anchor and blocks are checked again, and the documents must still exist. Otherwise the
  schedule is `failed` with the problems in `failure` (`reference_not_found`, `anchor_missing`,
  `unknown_block_type`, `document_gone`, `nothing_to_publish`). It is never half done.
- A successful one is an ordinary release, made by whoever scheduled it.
- A schedule that needs the storefront's catalogue (a page link, a missing anchor or a retired block)
  stays pending while the storefront does not answer. So does every later due schedule that shares a
  document with it, because releasing that first would be undone by the older one. The others go out.

### A failed schedule

- After the failure commits, store staff get the email `ops.builder_schedule_failed`
  (`src/builder/emails.py`, switchable on the Emails page, Greek and English) with the pages, the time in the
  store's timezone and the problems in plain words. The problem sentences are re-read from the stored code and
  params in the email's language (`errors.message_for`). A mail that cannot go out never undoes the
  failure.
- The dashboard shows a danger alert to anyone who may publish until it is acknowledged:
  `POST schedules/<id>/acknowledge`, or **Acknowledge the failure** in the read-only admin under Content, Page
  builder, Scheduled publishes. Acknowledging a schedule that did not fail is `400 schedule_not_failed`.
