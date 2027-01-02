# Page builder: the media library

The media library holds the images that a store's pages use. Read this before changing uploads,
imports, how a picture is resolved for the storefront, or the rewrite of stored documents.

| File | What it does |
|---|---|
| `src/builder/models.py` (`MediaAsset`, `BuilderRewriteRun`, `BuilderRewriteBackup`) | The stored rows |
| `src/builder/media_services.py` | The only writer of the library |
| `src/builder/media_api.py` | The routes |
| `src/builder/document_rewrite.py` | The only rewrite of stored drafts and versions |

## An asset

An image setting is a `media` reference to an asset's id, never a URL. The storefront gets:

- the size a browser shows (EXIF orientation applied), so it can reserve space and size `srcset`;
- a focal point, `focalX` and `focalY` from 0 to 1, to crop around;
- the alt text per language, at most 255 characters;
- `path` (`media/<schema>/uploads/builder/<name>`), which media-stream serves. The file is in the store's
  media directory (`src/tenant/storage.py`).

`alt` is a parler translation, not a JSON overlay like a block's settings, because the row stands alone
and a block's structure must not vary per language. The file of an asset never changes: a new image is
a new asset.

## Upload checks

Only raster images: an SVG can carry script and has no size to reserve. The rule is shared by every
image upload ([`image-uploads.md`](../image-uploads.md)): the media service's per-format byte caps and
a pixel budget. A still photo over them is shrunk where it can be, and GPS data is removed. That page
says which files are refused instead.

A refusal is `file_too_large`, `unsupported_image_type`, `image_too_large`, `invalid_image`,
`invalid_focal_point`, `unknown_locale` or `invalid_alt`.

## Deleting and changing an asset

- A delete of an asset that the current release uses is `409 media_in_use`, with `usedBy`.
- A draft that uses it is not in the reference index. Deleting the asset makes that draft's publish fail
  with `reference_not_found`.
- Changing a used asset's alt text or focal point moves the cache generation and the `builder` surface,
  because a release is immutable and media is resolved at render. An unused one purges nothing.

## Who may do what

| Who | Read | Write (upload, import, `PATCH`, `DELETE`) |
|---|---|---|
| Store `ADMIN` and `OWNER` | Yes | Yes |
| Store `STAFF` | Yes | No |
| AI app with `admin:builder:read` or `admin:builder:write` | `GET media`, `GET media/<id>`, `media/staff-resolve` | No. With `write`, for a person who may change the library: `403 agent_cannot_change_media`. Otherwise `403 permission_denied` |

The AI app rules are in [`publishing.md`](publishing.md), "AI apps".

## Routes

All are under `/api/v1/builder/`.

| Route | What it does |
|---|---|
| `GET media` (`?search=` on file name and alt text, `?ordering=createdAt\|sizeBytes`) | The library, newest first, each with `usedBy` |
| `POST media` | Multipart `file`, optional `focalX`, `focalY`, `alt` (JSON object, language to text) |
| `POST media/import` `{url, focalX?, focalY?, alt?}` | Brings in an image of this store, by path |
| `GET/PATCH/DELETE media/<id>` | `PATCH` changes the focal point and the alt of the languages named |
| `GET media/resolve?ids=&locale=` | Public. Only assets the current release uses |
| `GET media/staff-resolve?ids=&locale=` | Staff. Any asset, published or not |
| `GET preview-media/<token>?ids=&locale=` | Public. Only assets a share-preview link's documents use |

- The same image uploaded or imported again (SHA-256 of the bytes, `content_hash`) is not stored twice.
  The answer is the existing asset, with its own alt text and focal point, and `duplicate: true`.
- A resolve returns `{results: [{id, path, width, height, mime, focalX, focalY, alt}]}`, with alt in the
  asked language, else the default one. It takes 1 to `BUILDER_MEDIA_RESOLVE_MAX_IDS` (100) ids, else
  `invalid_ids`.

### Importing an image the store already shows

`POST media/import` turns an image the store already shows into an asset, so a block can reference it.
Only a path of this store is a source, never an address.

| Path | What happens |
|---|---|
| `media/<this store>/uploads/...` | Read from storage and copied into `uploads/builder/`, so deleting the asset never removes the original |
| Another store's `media/...` | `import_other_store` |
| `media/<this store>/` outside `uploads/` | `invalid_import_url` |
| Any other path, such as `/img/...` | Fetched from the storefront at `NUXT_INTERNAL_BASE_URL` with no redirect followed and the upload size limit while streaming |
| A scheme or host (`https://...`, `//host/...`, `file:`, `data:`) | `external_url_not_allowed`. The server does not fetch internet addresses for a staff member, which could be an internal service |
| A query, fragment, backslash, dot segment, space or control character | `invalid_import_url` |

A storefront redirect is `import_redirect`, a non-200 `import_not_found` and an unreachable storefront
`503 storefront_unavailable`. The bytes then pass the upload checks.

### Previewing images before they are published

The public `media/resolve` answers only what the current release uses, so an image picked in the editor
but not published would render empty. `media/staff-resolve` answers any asset to staff. A share-preview
link ([`publishing.md`](publishing.md)) uses `preview-media/<token>`, which answers only the assets in the
link's frozen documents, so a token never opens the library. An unknown, revoked or expired token is
`404 preview_link_expired`. Both staff and preview answers are `private, no-store`. The public one leaves
out any other id, and the storefront shows that block empty, because ids are sequential and an
unpublished image is not the public's to list.

## A rewrite in place, and the way back

`manage.py persist_block_upgrades` rewrites the stored drafts and versions of a store, which nothing else may
edit, and neither keeps history. `src/builder/document_rewrite.py` is the one place that does it.

- **A deleted page's documents are rewritten too**, because its versions are still stored. What is left
  as it is: [`upgrades.md`](upgrades.md#the-persist-run).
- **A draft moves to a new revision.** An editor that has it open is refused on its next save like any
  late save. A published draft stays published, and a scheduled publish waiting for its time names the
  new revision.
- **Lock order:** the store's release sequence, then the documents by key, as `publish`, `rollback`,
  `delete_page` and a scheduled publish do. Locking documents first would deadlock with a publish. A
  command reads the store to plan its writes only after `document_rewrite.lock_store`. Neither command
  locks library images.
- **What is replaced is kept.** In the same transaction, the old columns go into a
  `BuilderRewriteBackup`, one per draft and per version, under a run (`BuilderRewriteRun`: id, command,
  time). The command prints `backup run <id>` for each store it wrote. A draft is not kept as a version,
  because versions are the store's own history.

### Backups

`manage.py builder_rewrite_backups --tenant <schema>` lists a store's runs: id, time, command, number of
backups and any recorded decisions. A run id no reached store holds, given to `--restore` or
`--delete`, exits 1.

`--restore <run>` (with `--dry-run` to try it) puts a run back, **whole or not at all**. Each draft and
version gets its columns back without validation, its backup is deleted, and the restore ends with a
new release of the same versions. The command that made the run can then run again.

- A draft saved since, or a version rewritten since, cannot be put back. Then nothing of the store is
  restored, the rows are named and the command exits 1. Restore the later run first.
- `--leave-changed-rows` restores the rest and leaves those rows and their backups. The store then holds
  both shapes, which the storefront reads, and the command still exits 1.
- A run that gave pages their anchor is not restored while the storefront that serves needs it, or
  while the storefront does not answer. The command names the pages and writes nothing. Put the older
  storefront back first ([`anchors.md`](anchors.md)).
- A run of a command this release no longer has is refused, because its backups hold a shape this
  release cannot read. `--delete` removes it.

`--delete <run>` removes a run and its backups, and with them the way back. No sweep deletes them.

- It prints what it would delete and deletes only with `--yes`.
- One run id spans every store of its invocation, so with `--all-tenants` it also needs
  `--in-every-store`.
- The latest run of a store is kept unless `--latest-too` is given.

A backup is a copy of a draft or version, so it is the same kind of data
(`src/devtools/anonymise/exemptions.py`), and Django deletes it with its document or version.

The two references from a backup have no database constraint (`db_constraint=False`). A release older
than the backups deletes versions (checkpoint pruning, `src/builder/services/drafts.py`) and pages
without knowing them. A constraint would refuse those deletes, so a store could not be rolled back with
its backups. A database cascade is not available (`DB_CASCADE` is refused by `fields.E323`, because
`BuilderVersion` reaches its document with a Python one). A backup left without its version is removed
at the next restore of its run.
