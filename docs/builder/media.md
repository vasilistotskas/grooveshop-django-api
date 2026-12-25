# Page builder: the media library

## The media library

`MediaAsset` (`src/builder/models.py`) is an image in the store's library; an
image setting is a `media` reference to its id, never a URL. The storefront
gets what it needs to render it well: the size a browser shows (EXIF
orientation applied, so it can reserve space and size `srcset`), a focal
point (`focalX`, `focalY`, 0 to 1) to crop around, the alt text per
language, and `path` (`media/<schema>/uploads/builder/<name>`, what
media-stream serves). The file is in the store's media directory
(`src/tenant/storage.py`).

`alt` is a parler translation, unlike a block's settings (a JSON overlay):
the row stands alone and its text is one plain field, while a block's
structure must not vary per language.

`src/builder/media_services.py` is the only writer. Only raster images (an
SVG can carry script and has no size to reserve), held to the rule every
image upload shares ([`docs/image-uploads.md`](../image-uploads.md): the media
service's per-format byte caps and a pixel budget) (`file_too_large`,
`unsupported_image_type`, `image_too_large`, `invalid_image`,
`invalid_focal_point`, `unknown_locale`, `invalid_alt`). An import is cut
off at the largest of those caps while it streams.
The file never changes; a new image is a new asset.

A used asset cannot be deleted silently: the reference index of the current
release names every document that uses it, and a delete answers
`409 media_in_use` with `usedBy`. A draft that uses it is not in the index,
so deleting the asset leaves that draft's publish refused
(`reference_not_found`). Changing a used asset's alt text or focal point
moves the cache generation and the `builder` surface (a release is immutable
and the media is resolved at render, so the release cannot carry it);
changing an unused one purges nothing.

Staff (`StoreStaffModelPermissions`, so ADMIN and OWNER write, STAFF look).
An AI app's staff token is accepted too (`STAFF_AUTHENTICATION`, held to
`agent.staff_auth.AgentBuilderAccess`; `docs/builder/publishing.md`, "AI
apps"): it reads the library (`GET media`, `GET media/<id>`,
`media/staff-resolve`) with `admin:builder:read` or `admin:builder:write`,
and a write (upload, import, `PATCH`, `DELETE`) by an app holding
`admin:builder:write` for a person who may change the library answers `403
agent_cannot_change_media` (`media_services._require_writer`, before
anything is read). Any other app's write fails `AgentBuilderAccess` first:
the generic `403 permission_denied`.

| Route | |
|---|---|
| `GET media` (`?search=` on the file name and the alt text, `?ordering=createdAt\|sizeBytes`) | The library, newest first, each with `usedBy` |
| `POST media` | Multipart: `file`, optional `focalX`, `focalY`, `alt` (a JSON object, language to text). The same image again (SHA-256 of the bytes, `MediaAsset.content_hash`) is not stored twice: the answer is the asset already there (its alt text and focal point kept) with `duplicate: true` |
| `POST media/import` `{url, focalX?, focalY?, alt?}` | Bring in an image of THIS store by path (below); `duplicate: true` when it was already there |
| `GET media/staff-resolve?ids=&locale=` | Any asset of the library resolved like `media/resolve`, published or not; `private, no-store` |
| `GET/PATCH/DELETE media/<id>` | `PATCH` changes `focalX`, `focalY` and the alt of the languages named |

Public: `GET media/resolve?ids=1,2&locale=` (AllowAny) answers
`{results: [{id, path, width, height, mime, focalX, focalY, alt}]}` with the
alt in the asked language, else the default one. **Only assets the current
release uses are answered** (ids are sequential, and an image nobody
published is not the public's to list); any other id is left out and the
storefront shows that block empty.

### Importing an image the store already shows

`media_services.import_url` (`POST media/import`, ADMIN and OWNER) turns an
existing image into an asset so a block can reference it. Only a PATH of this
store is a source, never an address:

- `/img/...` (a file the storefront serves): fetched from
  `NUXT_INTERNAL_BASE_URL` with `allow_redirects=False` and the upload size
  limit while streaming; a redirect is `import_redirect`, a non-200
  `import_not_found`, an unreachable storefront `503 storefront_unavailable`.
- `media/<this store>/uploads/...` (already uploaded): read from the store's
  storage and COPIED into `uploads/builder/`, so deleting the asset never
  removes the original; another store's path is `import_other_store`, anything
  outside `uploads/` is `invalid_import_url`.
- A scheme or a host (`https://...`, `//host/...`, `file:`, `data:`) is
  `external_url_not_allowed`: the server does not fetch internet addresses on a
  staff member's behalf (an internal service could be one) and does not own them.
  A query, a fragment, a backslash, a dot segment, a space or a control
  character is `invalid_import_url`.

The bytes then go through the upload checks (`invalid_image`,
`unsupported_image_type`, `file_too_large`, `image_too_large`).

### Resolving media for a draft, a preview and a share link

The public `media/resolve` answers only what the CURRENT release uses, so an
image picked in the editor but not yet published would render empty.
`media/staff-resolve` answers any asset to staff for the editor's preview. A
share-preview link ([`publishing.md`](publishing.md)) has its own `GET preview-media/<token>?ids=`: it
answers only the assets the link's frozen documents reference (their `refs`
are frozen with them), so a token never opens the library; an unknown, revoked
or expired token is `404 preview_link_expired`. Both are `private, no-store`.

### A rewrite in place, and the way back

`persist_block_upgrades` changes every draft and every version of a store,
which nothing else may edit, and neither model keeps history.
`src/builder/document_rewrite.py` is the one place it does it.

- **Every document**, a deleted page's too: its versions are still stored, so
  its draft is moved with them.
- **A draft moves to a new revision.** Its content changed under whoever has
  it open, so a save that names the old revision is refused like any other
  late save. What a revision means is otherwise kept: a draft that was at its
  published revision stays there, and a publish waiting for its time names
  the new revision of the draft it froze.
- **Lock order.** The store's release sequence first, then the documents by
  key: the order of `publish`, `rollback`, `delete_page` and a scheduled
  publish. Locking documents first would deadlock with a publish arriving in
  between. Neither `persist_block_upgrades` nor `builder_rewrite_backups`
  locks library images. A command reads the store to plan what it writes only
  after `document_rewrite.lock_store`.
- **What is replaced is kept.** Before a row is rewritten, the columns about
  to be replaced are copied into a `BuilderRewriteBackup`, one per draft and
  per version, in the same transaction, under the run (`BuilderRewriteRun`:
  its id, the command, the time). The command prints
  `backup run <id>` for a store it wrote. A draft's old content is not kept as
  a version instead: a version is the store's own history (its numbers, its
  restore list), and one in the old shape would be the next thing to rewrite.

`manage.py builder_rewrite_backups --tenant <schema>` lists the runs a store
holds: id, time, command, number of backups, and any decisions recorded by an
older run. A run id that
no store the command reaches holds, given to `--restore` or `--delete`, exits
1: it is a mistyped id.

- `--restore <run>` (with `--dry-run` to try it) puts a run back in that
  store, **whole or not at all**. Each draft and version gets its columns
  exactly as they were, with no validation, and its backup is deleted; a
  restored draft moves to a new revision again. A row that does not hold what the run stored cannot be put back: a draft saved since is someone's
  work, a version rewritten since belongs to a later run (restore that one
  first). One such row and nothing of the store is restored, the rows are
  named, and the command exits 1.
- A run that gave pages their anchor is not put back while the storefront that
  serves needs it there: the command names the pages, writes nothing and
  exits 1. Put the older storefront back first
  ([documents](documents.md), "A page's anchor").
- `--leave-changed-rows` restores the rest of the run all the same and leaves
  those rows as they are, their backups kept. The store then holds both
  shapes, which the storefront reads, and the command still exits 1.
- A restore ends with a new release of the same versions, like the rewrite
  did. The command that made the run can then be run again. A run of a command
  this release no longer has is refused (exits 1, writes nothing), because its
  backups hold a shape this release cannot read; `--delete` removes it.
- `--delete <run>` removes a run and its backups, and with them the way back.
  Nothing else does: there is no sweep. It prints what it would delete (the
  run's time, command and number of backups, per store) and deletes only with
  `--yes`. One run id spans every store of its invocation, so `--all-tenants`
  is refused unless `--in-every-store` is given too. The latest run of a
  store is kept unless `--latest-too` is given.
- A backup is a copy of a draft or a version, so it is the same kind of data
  as those (`src/devtools/anonymise/rules.py`), and Django deletes it with its
  document or its version.

**Why a backup has no database constraint.** A release that predates a backup deletes versions (checkpoint pruning in `src/builder/services/drafts.py`) and pages without knowing the backups exist. Django's cascade is Django's: the database would
not delete a backup, it would refuse the delete of the version. A
database-level cascade is not available here (`DB_CASCADE` is refused by the
system check `fields.E323`, because `BuilderVersion` reaches its document
with a Python-level one). So the two references from a backup carry no
database constraint (`db_constraint=False`): the older release deletes what
it deletes, a store can be rolled back with its backups in place, and a
backup left without its version has nothing to restore and is removed at the
next restore of its run.
