# Page builder: writes, releases, the API, previews and scheduled publishing

## Writes

`src/builder/services/` is the only writer (permission first, then the
catalogue, then the write; `access.py` the permissions, `review.py` the
catalogue and the preview, `drafts.py` the draft and its versions,
`releases.py` which release is current, `publishing.py` the releases,
`pages.py` the page delete):

| Function | What |
|---|---|
| `save_draft` | `If-Match` revision (`0` creates); a stale one is `409 revision_conflict` with `currentRevision`, `updatedBy`, `updatedAt`, `agent`; saving what is stored changes nothing; an AI app's save is also a `checkpoint` version credited to it, after the person's draft it replaces (see "AI apps") |
| `create_checkpoint` | A named save; the same content is the same version; older unreleased checkpoints and restores beyond the setting are pruned |
| `restore_version` | Back as the draft (revision + 1), not validated, with its page's anchor if it was stored before the page had one ([documents](documents.md), "A page's anchor"); records a `restore` version naming the source number (nothing new when the newest version already holds that content); an AI app's keeps the draft it replaces first |
| `discard_draft` | The draft becomes the published version, with its page's anchor if that lacks it; an AI app's keeps the draft it throws away first |
| `publish` | Checks the revisions its person reviewed (below), then validates every named draft (references included), reports every problem with its `document`, creates the versions, one release, one transaction, per-store advisory lock for the release number; `nothing_to_publish` when nothing changed |
| `rollback` | A new release with an older release's map; `anchor_missing` when it would bring back a page without its working part, `unknown_block_type` when it would bring back one with a block the storefront no longer has |
| `publish_version` | A new release that repoints ONE key at one of its stored versions and leaves every other document and the draft alone; its references must exist (`reference_not_found`) and its page's anchor be in it (`anchor_missing`), `nothing_to_publish` when it is already the published one; the document counts as published only if its draft is exactly that version |
| `delete_page` | The delete permission (`builder.delete_builderdocument`); a released page leaves the store with a new release; a page another released document links to is `page_in_use`, its `params.documents` the linking documents' keys (sorted, comma-separated) for the client to name, its message naming none |

**One retired block refuses a whole rollback.** `rollback` repoints every
document whose version differs from the one served, and is refused as a whole
when one of the versions it would bring back holds a block the storefront no
longer has: served, that page would be empty. An older release without one is
brought back as ever. The refusal names each document that stops it
(`document` of its issues); the others can still go back one at a time, with
`publish_version`, and so can these, to a version that holds only blocks the
storefront has.

**The order in which a block is retired:**

1. No draft, published page, waiting publish or share link of any store holds
   it.
2. This service's release whose pinned block lists lack it is live **before**
   the storefront without it. The pinned lists say which stored copies are asked
   about, so that a rollback needs no storefront while nothing is suspected; a
   storefront ahead of them would let an old version with the block be released.
3. Nobody publishes while that storefront rolls out: until it serves, the older
   one still offers the block, and for `BUILDER_CATALOGUE_REVALIDATE_SECONDS`
   after that a process may still judge by its answer.
4. Then look again as in step 1. A page that holds the block after all shows
   nothing in its place, and is mended by publishing a version without it.

**What the person reviewed is what goes out** (#856). `publish`,
`schedule_publish` and `preview_links.create` take `revisions`, each named
document's `draftRevision` as its person reviewed it, and check it under the
documents' row locks before anything else (`drafts.check_reviewed`): a
draft that moved since, such as an AI app's save between the person's last
look and their click, is `409 revision_conflict` (the body `save_draft`
answers), so the editor reloads and the person sees the change first,
instead of releasing or sharing it in their name. `revisions` must name
exactly the documents (`400 revisions_mismatch`), and a call without it is
refused like any missing field. The keys travel as written
(`builder.rendering`: camel-casing would read `page:sale2026` as
`page:sale_2026`).

## What a release moves

`BuilderRelease` is `invalidated_by` of the `builder` surface
(`src/builder/cache_surfaces.py`: the storefront's `builderChrome` handler,
its cached `builderPageDocument`, `builderDataTargets` and `builderDataMedia`
functions, every cached route, `invalidates_tenant_config=True`, so the
Cloudflare edge purge follows) and `src/tenant/signals.py: bump_generation_on_builder_release` moves
`Tenant.cache_generation` in the release's own transaction. Each release also
rebuilds `BuilderPageText` from the pinned catalogue and queues changed page
documents for Meilisearch (`docs/builder/brain.md`). A draft save or
a checkpoint purges nothing: no public read touches a draft.

## The API

All under `/api/v1/builder/`. Bodies are camelCase, **except a document's
own content** (`draft`, `i18n`, `data`, `theme`, `groups`, `page`,
`versions`): its keys are the storefront's and travel untouched
(`src/builder/rendering.py`).

Staff (`StoreStaffModelPermissions`), with a person's credentials (the
editor's `StaffBearer` session, a staff API token, the admin session) or an
AI app's staff access token (see "AI apps"):

| Route | |
|---|---|
| `GET documents` (`?kind=theme\|group\|template\|page`, another value is `400 invalid_kind`), `GET documents/<key>` | List / draft + `draftRevision` + `ETag` |
| `PUT documents/<key>/draft` | Autosave, `If-Match` required (`428 precondition_required`) |
| `DELETE documents/<key>` | A page, `If-Match` required |
| `POST documents/<key>/discard`, `.../checkpoint` | |
| `GET documents/<key>/versions`, `.../versions/<n>`, `POST .../versions/<n>/restore` | |
| `POST documents/<key>/versions/<n>/publish` `{note}` | Release that version of that key alone (a release, not a rollback: `rolledBackFrom` is empty) |
| `POST publish` `{documents: [key], revisions: {key: draftRevision}, note}`, `POST rollback` `{release, note}`, `GET releases` | A release lists `versions` (`{key: version id}`) and `documents: [{key, versionNumber, changed}]`: each document it holds at which version number, and whether it differs from the release before it (the first changes everything) |
| `POST publish/check` `{documents: [key]}` | What the publish would do, writing nothing: `{ok, changed: [key], problems: [{document, path, code, message, params?}]}`. `changed` are the documents whose draft differs from the version the current release holds (by content, so editing back to the released text is not a change); `nothing_to_publish` is a problem when none is. Same permission as the publish for a person, the change permission for an AI app (which never publishes); no lock taken; unknown document 404, no catalogue 503 |

Roles: `builder` is in `STORE_SETTINGS_APP_LABELS` and
`STAFF_READ_ONLY_APP_LABELS`: ADMIN and OWNER edit and publish, STAFF may
only look.

Public: `GET published/<page_key>?locale=` (AllowAny) answers
`{release, locale, theme, groups: {name: doc}, page: doc}` from the current
release, resolved for the locale (overlay merged, disabled nodes dropped
with their children, `disabled` removed); `page` is the page of that key,
else the template of that name; `404 page_not_published` otherwise. It
never reads a draft and never calls the storefront. The resolved page is
cached under `builder:<schema>:r<release id>:<page_key>:<locale>`: immutable
per release, never purged. The key holds the release's PRIMARY KEY, not its
number: a number can come back (a store's builder data deleted and seeded
again starts at 1) and would serve the old release's content; an id never
does. The current release id
is kept under the store's cache generation, so a warm read touches neither the
database nor anything else.

`GET published?locale=` (AllowAny) is the page-less read: what every page needs
and none owns. `{release, locale, theme, groups, pages}`: the theme and groups
resolved like the page read, and `pages` listing every `page:` and `template:`
document of the current release as `{key, kind, updatedAt}` (`key` the
suffix, `updatedAt` when its version was made, for the sitemap's `lastmod`).
A store with no release answers `{release: 0, theme: null, groups: {}, pages:
[]}`, not 404. Cached under `builder:<schema>:r<release id>:chrome:<locale>`,
immutable per release; the `builder` surface purges the storefront's
`builderChrome` handler and its cached `builderPageDocument` function.

`GET link-targets?product=1,2&category=3&blogPost=4&blogCategory=5`
(AllowAny) is what the storefront resolves link references with:
`{kind: {id: slug}}` for the kinds asked about, one query per kind. An id
that is missing, inactive or unpublished is absent (the rules a publish
checks references with: active product and category, published post, any
blog category). Slugs are the same in every language. At most
`BUILDER_LINK_TARGETS_MAX_IDS` ids per kind; an id that is not a positive
integer, or too many, is `400 invalid_link_targets` naming the `param`. The
query keys are camelCase on the wire (the camel-case middleware underscores
them before the view reads them).


### Every refusal is declared

An operation declares each status it can answer, with its body, so the
storefront needs no schema of its own for a refusal:

- `400`: `ApiValidationError`, `ApiError` and, where it checks a document, a
  schedule time, a preview or a presence list, `BuilderDocumentInvalidError`
  (`errors: PublishProblem[]`).
- `404` (`not_found`, `preview_link_expired`, ...), `503`
  (`storefront_unavailable`) and `428` (`precondition_required`): the plain
  `{detail, code}`.
- `403 agent_cannot_publish`, the plain body, on every operation an AI app
  is refused (publish, publish a version, rollback, delete a page, the four
  schedule writes); `403 agent_cannot_change_media` on the media library's
  writes (upload, import, change, delete; `docs/builder/media.md`).
- `409`: `BuilderRevisionConflict {code: revision_conflict, currentRevision,
  updatedBy, updatedAt, agent}` on every operation that takes `If-Match`;
  a publish, a schedule or a share whose `revisions` a draft moved past
  answers the same body under its plain 409 declaration (the body carries
  `code` and `detail`; declaring the richer shape there would add a `code`
  value the live storefront does not know while it requires the fields the
  live Django did not declare, a deadlock the contract gate refuses both ways);
  `BuilderMediaInUse {code: media_in_use, usedBy}` on deleting an asset;
  otherwise the plain body (`schedule_not_pending`, `schedule_not_failed`).

`tests/response_contract.py` holds every request a test makes to it: under
`/api/v1/builder/` a path no operation fits, an answer whose status its
operation does not declare (other than 401/403, answered before any view),
or a JSON body that does not satisfy the declared schema fails the test
that provoked it. A declared answer that is not JSON is judged for its media type, or for an
empty body. So a new operation or a new refusal that a test reaches cannot go
undeclared.

## AI apps

A store's admin or owner can connect an AI app (Claude, ChatGPT) to the
store's staff MCP server and let it edit the pages' drafts
(``docs/api-staff-identity.md``, "AI apps"). It calls these same routes with
its own access token, never with the person's session; it reads, edits
drafts, checks a publish and shares a short-lived preview, and never
publishes.

- **What it needs.** The store's ``staff_ai_access`` switch (off: 404) and
  a scope granted on the consent page whose role permission its person
  holds: a read (GET, HEAD, OPTIONS) takes ``admin:builder:read``
  (``builder.view_builderdocument``, every store role) or
  ``admin:builder:write`` (``builder.change_builderdocument``, ADMIN and
  OWNER); any other method takes ``admin:builder:write`` alone, so a STAFF
  member's app reads and gets 403 on every write.
  ``agent.staff_auth.AgentBuilderAccess`` is first in every staff view's
  permissions, the media library's included. The role is read without
  ``has_perm``'s superuser short-circuit.
- **What it reads.** Everything a staff route answers, plus ``GET
  catalogue``: the storefront's catalogue its writes are validated against
  and the document limits (below). The media library it may only read
  (``docs/builder/media.md``).
- **It never publishes.** ``access.require_permission`` refuses an AI app
  the publish and delete permissions (``AGENT_REFUSED_PERMISSIONS``) with
  ``403 agent_cannot_publish`` before anything is read, so every path that
  releases or schedules is covered by the one check: publish, publish a
  version, rollback, deleting a page (a release when the page is released),
  and scheduling, rescheduling, cancelling or acknowledging a schedule.
  ``POST publish/check`` stays open to it with the change permission instead
  of the publish one (``publishing.check_publish``), so it can tell its person
  what a publish would answer. Presence, the live preview and share-preview
  links stay open: a link shows the drafts to whoever the person gives it to
  and puts nothing in front of visitors; an AI app's link opens for
  ``BUILDER_AGENT_PREVIEW_LINK_TTL_SECONDS`` and carries ``agent``
  (below).
- **Every write is credited and can be undone.** Its draft save, restore and
  discard first freeze the draft they replace as a ``checkpoint``, unless the
  newest version already holds it (``_keep_before_agent``), credited to who
  saved that draft, as a person: every AI write leaves a version equal to the
  draft, so a draft no version holds was saved by a person. The save itself
  is then a ``checkpoint`` version, the restore its ``restore`` version, the
  discard a ``restore`` of the published version (a ``checkpoint`` of the
  empty document when nothing is published), so the draft every app write
  leaves is held by a version of the app's; all carry ``agent``, the app's
  name, with ``created_by_staff_id`` the person.
  ``GET documents/<key>/versions`` answers ``agent`` (``null`` for a person),
  so the history can say "AI via <agent>". `BuilderDocument.updated_by_agent`
  records the app that last saved the draft (cleared when a person saves), so
  document responses and `409 revision_conflict` bodies carry `agent` too.
  Each write can make two versions.
  An app's versions are pruned apart from a person's
  (``BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT`` beside
  ``BUILDER_UNRELEASED_CHECKPOINTS_KEPT``), so its many small edits never push
  out a person's saves or the draft of theirs frozen before it wrote.
- **What the check costs.** The frozen draft is validated against the
  current catalogue, so its restore and discard fetch the catalogue too (a
  person's only for a page that lacks its anchor), and a stored draft that no
  longer validates refuses the app's write (``400 invalid_document``, about the
  stored draft) until a person fixes it. A draft that lacks only its page's
  anchor refuses nothing: it is frozen with the anchor
  ([documents](documents.md), "A page's anchor"). It is never frozen unvalidated: a version is valid when it
  is made, which is what lets a person publish it without checking it again
  (``publish_version``), and its ``refs`` drive that publish's reference
  check.
- **A token issued to no app is refused** (401): it would otherwise count as
  a person, with a person's right to publish.

## The editor's assistant

The editor's own AI assistant runs in the agent gateway with the store's AI
profile and proposes changes; it writes nothing. The person keeps a change in
the editor, which saves it at once through the editor's own session with
``PUT documents/<key>/draft {draft, i18n, assistant: true}``:

- **Credited like an app's write.** The draft it replaces is frozen first
  (``_keep_before_ai``), and the save is a ``checkpoint`` version with
  ``assistant`` set, ``agent`` empty and the person as ``created_by_staff_id``.
  ``GET documents/<key>/versions`` answers ``assistant``, so the history
  says the change came from the assistant and can go back to before it.
  These versions are pruned with the AI apps' (``prune_unreleased_checkpoints``).
- **The person's write.** The flag adds a version and a label and lifts
  nothing: the person's role decides as for any save, and the ``If-Match``
  revision still refuses a save over someone else's. An AI app that sends it
  is refused (``400 assistant_not_for_apps``): its writes are credited to it.
  Like an app's write, the keep freezes the draft it replaces as a version,
  and a version is always valid (a person publishes it without checking it
  again), so a stored draft that no longer validates against the current
  catalogue refuses the keep with its problems, as it refuses an app's write
  ("What the check costs" above). The editor saves the person's pending edit
  first, and the kept copy is that draft plus the change, so it carries the
  same problems.
- **What the panel shows first.** ``GET builder/assistant``
  (``src/builder/assistant.py``) answers ``{available, settingsUrl, budget:
  {exhausted, resetsAt}}``: whether the store has an AI profile, the store
  admin page of the profile and budget only for a person who may change the
  store's own row (``tenant.change_tenant``: Admin, Owner; null for anyone
  else, as ``builder/features`` answers a feature's page), and this month's
  budget with the moment it renews. The gateway checks the profile and the
  budget again on every ask.
- **Its session check.** The gateway runs the assistant only for an editor
  whose ``StaffBearer`` token ``GET builder/staff-session`` answers, and
  reports its tokens as ``AIFeature.builder``, held to the store's monthly
  budget with the chat's (``src/tenant/ai_usage.py``).

## The live preview

`POST builder/preview/resolve` (`src/builder/services/review.py: preview`,
`src/builder/published.py: preview`) answers what the public read would answer if
the editor's **unsaved working copies** were released now, so the editor can
render a page without saving or publishing it.

```json
{"pageKey": "about", "locale": "en",
 "documents": {"page:about": {"draft": {...}, "i18n": {...}}}}
```

- The answer is `GET published/<pageKey>`'s: `{release, locale, theme, groups,
  page}`. Each copy replaces the current release's document of the same key
  (`theme`, `group:<n>`, `template:<n>`, `page:<n>`, a page before a template
  of the same name); everything not sent is the release's; a store with no
  release answers `release: 0`. A working copy has `version: 0`.
- **One code path.** `published.assemble` puts a page together for the
  release read and for the preview alike (overlay merged, disabled nodes
  dropped); the preview only supplies the documents. The test that pins it
  sends the stored drafts and compares the answer to the public read.
- Every copy is validated like a draft save (`400 invalid_document`, every
  problem with its `document`; references are not checked, as on a save; no
  copies need no catalogue). At most `BUILDER_PREVIEW_MAX_DOCUMENTS` copies
  (`too_many_documents`). A page that neither a copy nor the release has is
  `404 page_not_published`. A missing, unknown or unserved `locale` falls back
  to the store's default language.
- Nothing is stored and nothing is cached: `Cache-Control: private,
  no-store`. Allowed to every store role (`builder.view_builderdocument`), so
  the read-only editor of a STAFF member previews too. A map of document keys
  is not camel-cased (`PreviewJSONParser`).
- Cost: a fixed handful of queries (the release, its versions) plus the
  validation.

## The editor's link pickers

Staff routes (`StoreStaffModelPermissions`, so every role looks), in
`src/builder/link_picker.py`. The existence rule is `references.VISIBLE`, the one
the publish check and `link-targets` use; the pickers add no second copy of
it. No route is built here: the storefront composes the path from the slug.

- `GET link-search?q=&kinds=&locale=` answers `{results: [{kind, id, label,
  slug, active}]}` over `product`, `category`, `blogPost`, `blogCategory`,
  `page` and `contentPage`, and when asked for by name `topic`, which has no
  page to link to (`kinds` a comma-separated list, what a link may point at when
  omitted, an unknown one `400 invalid_link_search`). Grouped by kind in the order of
  `kinds`, each group by label, at most `BUILDER_LINK_SEARCH_LIMIT` of a kind.
  `q` matches the label (in `locale`, else the default language, else the
  slug) or the slug, and a product's id. A `q` shorter than
  `BUILDER_LINK_SEARCH_MIN_CHARS` is an empty list, not an error. Only what a
  setting may point at is offered, so `active` is always true. `id` is a number
  for the four catalogue kinds and `topic` and the key or slug for `page` and
  `contentPage`; a `page` result also has `source` (`page` for a store page,
  `template` for a fixed page type). A page is labelled with its SEO title in
  `locale`, else its default one, else its key; a template with its key.
- `GET link-labels?product=1,2&category=&blogPost=&blogCategory=&page=&contentPage=&topic=&locale=`
  answers `{kind: {id: {label, active}}}` for the ids asked about, so a stored
  reference shows its name: `active` is the same rule, an inactive or
  unpublished record keeps its `label` with `active: false`, and an id that
  exists nowhere is `{label: null, active: false}`. A `page` entry also has
  `source`; a key that is both a store page and a fixed page type is answered
  as the page, as the public read does. At most `BUILDER_LINK_TARGETS_MAX_IDS`
  per kind, otherwise `400 invalid_link_targets` with the `param`. The ids
  are keys of the answer and are not camel-cased (`LinkLabelsRenderer`).

Both cost one query per kind: the label is a database annotation, not a read
per row.

## Share-preview links

`src/builder/preview_links.py`, `BuilderPreviewLink`. A store shows unpublished work
to someone without an account:

- `POST preview-links {documents, revisions, note?}` (the change permission: ADMIN and
  OWNER) validates the current drafts like a draft save (references are not
  checked) and **freezes** them in the link, outside the version history: no
  `BuilderVersion` is made, so numbering, retention and releases are untouched.
  It answers `{token, id, documents, note, createdBy, agent, createdAt,
  expiresAt}`;
  the token (`secrets.token_urlsafe(32)`, 256 random bits) is in this answer
  only, the database holds its SHA-256. A link lives
  `BUILDER_PREVIEW_LINK_TTL_SECONDS`; `BUILDER_MAX_PREVIEW_LINKS` may be open
  at once (`too_many_preview_links`) and a link takes at most
  `BUILDER_PREVIEW_MAX_DOCUMENTS` documents.
- An AI app may create one for its person: it lives
  `BUILDER_AGENT_PREVIEW_LINK_TTL_SECONDS` (an hour by default) instead,
  `BuilderPreviewLink.agent` records the app's name (`agent` in the answer and
  the list, `null` for a person's link, so the editor can say "AI via
  <agent>"), and it is listed and revocable like any other; an app ends only the links it made for its person, matched on its OAuth client's id (`BuilderPreviewLink.agent_client_id`, which a rename does not change and a namesake app does not share), and apps have their own limit of open links (`BUILDER_MAX_AGENT_PREVIEW_LINKS`, 5 by default), apart from people's.
- `GET preview-links` lists the open ones (no token), `DELETE
  preview-links/<id>` revokes one at once (the change permission; STAFF may
  list).
- `GET preview/<token>/<pageKey>?locale=` (AllowAny) answers the shape of
  `published/<pageKey>`, the frozen documents standing in for the current
  release's of the same keys, through the same code as the preview
  (`published.preview`): later edits and publishes do not change what was
  shared, the rest of the page is the live release's. A token that is
  unknown, revoked or expired is one answer, `404 preview_link_expired`;
  a page neither the link nor the release has is `404 page_not_published`.
- **Not cached, not indexed**: `Cache-Control: private, no-store` and
  `X-Robots-Tag: noindex, nofollow`. The edge's storefront-pages rule already
  excludes `/api`, so this route is never stored; the storefront page that
  renders a shared preview must answer `private, no-store` too, because the
  rule caches anything else an origin marks cacheable
  (`grooveshop-infrastructure/docs/cloudflare-zone-settings.md`).
- It shows nothing the published read does not: the live release's documents
  and the shared drafts, no store data, no staff identity (the list names who
  shared a link, to staff only).
- `builder.tasks.purge_expired_preview_links` (daily, per store, suspended
  stores included: `tenant.tasks.fanout_purge_expired_builder_preview_links`)
  deletes the expired links and the drafts they hold. The staging anonymiser
  deletes the table (`src/devtools/anonymise/rules.py`): a link is a credential.

## Presence

`POST builder/presence {documents: [key]}` is the editor's heartbeat and
`DELETE builder/presence` its sign-out (`src/builder/presence.py`). The heartbeat
names the documents the editor has open (the full list: ones left out are let
go of) and answers `{documents: {key: [{id, name, since, agent}]}}`: who ELSE
sent a heartbeat or wrote a draft for each, oldest first, the caller's own
entry left out (`agent` is the AI app's name, `null` for a person; the
caller's own AI apps are listed). It is a hint, not a lock: the draft's
`If-Match` revision still decides a save.

- Kept in the cache under the active schema (a heartbeat or app write on one
  store is invisible on another, `tests_mt/test_builder_presence_isolation.py`),
  never in the database, with people and AI apps in separate keys so each kind
  keeps its own set and record shape: for a person,
  `builder:presence:who:<document>:<staff id>` (`{name, since}`, for
  `BUILDER_PRESENCE_TTL_SECONDS`), the per-document set
  `builder:presence:on:<document>`, and `builder:presence:open:<staff id>`
  (never touched by an AI app, so an app's write or heartbeat never closes the
  person's own open documents and signing out never clears an app's record);
  for an AI app, `builder:presence:app:<document>:<member>`
  (`{id, name, since, agent}`, for `BUILDER_AGENT_PRESENCE_TTL_SECONDS`,
  written post-commit on a successful AI app `save_draft`, `restore_version` or
  `discard_draft`, or on an app's heartbeat — an app need not send a heartbeat,
  though one it sends counts too; a post-commit cache error is logged and never
  fails the save) and the per-document set
  `builder:presence:apps:<document>`. A member whose record expired drops out
  of the answer and out of its set at the next read; `since` survives repeated
  heartbeats or app writes and starts again after a lapse.
- A key that is not a document key is `400 invalid_document` (`invalid_key`),
  more than `BUILDER_PRESENCE_MAX_DOCUMENTS` is `too_many_documents`; a
  refused heartbeat or refused draft write changes nothing.
- Every store role may call it (`builder.view_builderdocument`), so the
  read-only editor of a STAFF member is seen too.

## The catalogue

`GET catalogue` (`src/builder/views/catalogue.py`,
`review.offered_catalogue`, any store role) is what an AI app writes blocks
with: `{catalogue, limits, languages}`. `catalogue` is the body the storefront answered
for this store (`Catalogue.payload`, the copy `builder.storefront` holds and
validates every save against), served as it came (`CatalogueRenderer`: its
keys are the storefront's and are not camelCased; in the short form its
`$defs` and `childGroups` come with it, `documents.md`), less every block whose
store feature is off or unknown here, since introducing one on a save would be
refused (`feature_disabled`, `unknown_feature`). A group of `childGroups` may
still name such a block: the reader takes a type that is not among `blocks` as
one this store does not have. `limits` are
`{maxSectionsPerDocument, maxBlocksPerNode, maxDepth, maxDocumentBytes}` from
`BUILDER_MAX_SECTIONS_PER_DOCUMENT`, `BUILDER_MAX_BLOCKS_PER_NODE`,
`BUILDER_MAX_DEPTH` and `BUILDER_MAX_DOCUMENT_BYTES`; a block's own `limits`
can only tighten them. `languages` is `{base, overlays, served}`: a draft's
settings are written in `base` (`PARLER_DEFAULT_LANGUAGE_CODE`) and its `i18n`
overlay holds only `overlays` (the other `available_language_codes()`), the
platform's, whatever the store's own default language; `served` is what the
store serves (`Tenant.served_locales`: `available_locales`, or its default
alone). A text is always written in `base`, where the draft's settings live and
the save validates it, and in every overlay language in `served`; an overlay
language the store does not serve may stay empty: the storefront never shows
it. A client that
writes texts reads them here. No catalogue is `503 storefront_unavailable`, as on a
save. The schema declares `catalogue` an open object with `hash` and
`blocks`: the block shapes are the storefront's.

## Which features are on, and where to turn one on

`GET features` (`src/builder/features.py`, any store role) answers `{features:
{<name>: {on, turnOnUrl}}}` for every name of `TenantConfig.features`
(`src/tenant/features.py: STORE_FEATURES`), so the editor can mark a block whose
feature is off (`feature_disabled`) and offer "Turn on <feature>" without
copying the plan/setting split or guessing admin addresses. It reads the table
and the request-scoped state the admin uses (`admin.features.StoreFeatures`),
so it cannot disagree with the 404 gates or the sidebar.

- `on`: the plan flag and every setting the feature needs are on.
- `turnOnUrl`: the store admin's change page of the first setting that is off,
  on the store's own API host (`get_tenant_api_base_url`). Every declared
  setting has its row (`migrate` creates the missing ones, and the settings
  admin refuses to delete a declared one: `src/admin/system.py: SettingAdmin`), so
  the page exists; a name with no row, which only an undeclared setting can
  be, has no link.
  `null` when the feature is on, when the plan keeps it off (only the platform
  can change that), or when the caller's role lacks
  `extra_settings.change_setting` (`CONFIGURE_PERMISSION`: Admin and Owner hold
  it, Staff do not).
- A feature that needs several settings offers the first off one in the order
  the table lists them (the cart needs the catalogue first).

## Scheduled publishing

`src/builder/scheduling.py`, `src/builder/tasks.py`, `BuilderScheduledPublish`. A
publish can wait for a time:

- `POST schedules` `{documents, revisions, scheduledFor, note}` checks exactly what a
  publish checks (the revisions reviewed, every draft valid, references existing, something to
  change) **now**, and **freezes** the drafts as versions held by the
  schedule. What goes live is what was checked, whatever is edited meanwhile.
  `scheduledFor` is an ISO 8601 time; one without an offset is read in the
  store's timezone (`settings.TIME_ZONE`, Europe/Athens). Refused:
  `schedule_in_the_past`, `schedule_too_far` (`BUILDER_SCHEDULE_MAX_DAYS`),
  `invalid_schedule_time`, `too_many_schedules`
  (`BUILDER_MAX_PENDING_SCHEDULES`), `nothing_to_publish`. Frozen versions
  are protected from checkpoint retention while the schedule is pending.
- `GET schedules` (`?status=pending|published|cancelled|failed`),
  `GET/PATCH/DELETE schedules/<id>`: `PATCH {scheduledFor}` moves it,
  `DELETE` cancels it (it stays listed as `cancelled`); once it has run or
  been cancelled, `409 schedule_not_pending`.
- The sweep `builder.tasks.run_due_publishes` runs every minute per store
  (`tenant.tasks.fanout_run_due_builder_publishes`, beat entry
  `run-due-builder-publishes`). Each due schedule is one transaction under
  the per-store release lock with `select_for_update`; the status change is
  inside it, so a retry, an overlapping sweep or a second worker finds it
  spent, and a cancel racing the sweep wins or loses cleanly.
- At execution the references and the page's anchor are checked again and the
  documents must still exist. A schedule that cannot be released
  (`reference_not_found`, `anchor_missing`,
  `document_gone`, `nothing_to_publish`: something else already released
  those versions) is `failed` with the problems in `failure`, never half
  done. Otherwise it is the ordinary release (made by who scheduled it): the
  cache generation and the `builder` surface move at that moment.
- A schedule whose links name a page, or which froze a page before it had its
  anchor, is checked against the storefront's
  catalogue ([documents](documents.md), "References, not copies"), read once
  per sweep and before any lock. While the storefront does not answer it stays
  pending, and so does every later due schedule that shares a document with a
  waiting one (released first, it would be replaced by the older one); the
  others go out, and the next sweep tries again.
- **A failure reaches a person.** When the sweep marks a schedule `failed`,
  after that commit it sends the store-staff email `ops.builder_schedule_failed`
  (`src/builder/emails.py`, area `ops`, switchable on the store's Emails page like
  the other `ops.*` alerts; Greek and English) naming the pages, the scheduled
  time (store timezone) and the problems in plain words. The problem sentences
  are re-read from the stored code and params in the language of the email
  (`errors.message_for`), not the language the sweep ran in. A mail that cannot
  go out never undoes the failure. The store dashboard shows a danger alert to
  anyone who may publish while a failed schedule is unacknowledged;
  `POST schedules/<id>/acknowledge` or the **Acknowledge the failure** action of
  Content, Page builder, Scheduled publishes (read-only admin) takes it away.
