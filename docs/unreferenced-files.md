# Uploaded files nothing uses

Django never deletes a `FileField`'s file when the field gets another file or its row is deleted. One weekly
sweep removes such files, by one rule for every public upload. Read this before you add a file field, a
column of a new database type, or a way to delete files.

Profile photos are the exception: erasure owes their removal, so they do not wait for the sweep
([below](#profile-photos)).

| File | What it does |
|---|---|
| `src/core/unreferenced_files.py` | `survey` and `sweep` |
| `src/core/models.py` | `UnreferencedFile`: since when a file has had no row |
| `src/core/tasks.py`, `src/tenant/tasks.py` | `purge_unreferenced_files` and its per-store fan-out |
| `src/settings/schedule.py` | `purge-unreferenced-files`, Sundays 05:00 |
| `src/core/management/commands/report_unreferenced_files.py` | a read-only report |

## When a file is deleted

A file below `MEDIA_ROOT/<store>/uploads/` is deleted only when all of these hold:

1. No row of the store, of the platform (`public`) or of any other store names it.
2. Every weekly check for `UNREFERENCED_FILE_GRACE_DAYS` (60) has found that, and the file itself is at
   least that old.
3. The store setting `UNREFERENCED_FILES_DELETE_ENABLED` is on. It is **off** by default, and the sweep then
   only records and counts.

Rows share files (a library image used as a cover, an image pasted into three texts, an older version of a
page), so a file is never deleted by hand when one row lets go of it.

## What counts as a reference

The database's catalogue is read, never a list of fields: every column of every table in the schema whose
type can hold text (`varchar`, `text`, `jsonb` and arrays of them). So no code has to name these:

| Where a name can be | Examples |
|---|---|
| File columns, and rows that share a file | `ProductImage.image`, `MediaAsset.file` |
| Rich text and translations | `BlogPostTranslation.body`, `PayWayTranslation.instructions` |
| Page-builder JSON | drafts, translations, kept versions, preview links, rewrite backups |
| History tables | `HistoricalTextOverride`, `django_admin_log` |
| Settings and store texts | `extra_settings_setting`, `TextOverride` |
| The platform's row of the store | `tenant_tenant` |
| Columns and tables Django no longer knows | a column a release took out of state ([migrations](migrations.md)) |

A reference is the file's **own name** (`cover_aB3.jpg`) anywhere in a value, in any letter case, after
undoing JSON escapes, HTML entities and percent encoding as many times as they were applied.

- The folder is not compared, so the same name in another folder keeps the file.
- In another store's rows a name counts only in a row that also spells this store's schema, as every URL of
  its files does.

Some names cannot be searched for reliably, so such files are always kept and counted:

- a character other than letters, digits, `.`, `_` and `-`, or no extension;
- a letter that becomes two characters when its case changes, one of them no letter (`İstanbul.png`);
- a character past U+FFFF, which JSON spells as two;
- an extension that is not plain ASCII (`photo.ſvg`), which PostgreSQL compares by other rules.

## The grace period

It counts from when the last reference went (`UnreferencedFile.first_seen_at`), not from the upload. An old
image replaced yesterday is still in cached pages, sent emails and database dumps.

- It is longer than the oldest dump that can be restored (`DATABASE_DUMP_RETENTION_DAYS` plus four weekly
  off-site copies), since a restored database names the files of its own date.
  `tests/unit/core/test_unreferenced_files.py` holds the two together.
- The sweep looks once a week, so the period restarts when a check finds the file named, or when no check
  looked for more than 15 days. A file named and released between two checks keeps its first date.
- After it, an old email that links the image shows a broken picture. The media service and the CDN may
  serve renditions of the file until they expire.

## What it never touches

- **Private files** (invoices, receipts, expense and contact attachments, data exports, catalogue files,
  store exports) under `tenant.storage.private_media_root()`. The sweep never opens it, and refuses to run if
  it and the uploads overlap.
- Anything outside `uploads/`, including database dumps and the platform's own `public` folder (the fan-out
  reaches stores only).
- Links: a link inside `uploads/` is not followed, and an `uploads/` that is itself a link is refused.

## When the sweep refuses

It deletes nothing it has not proven unused. Each of these ends it with an error, and the task fails:

| Cause | What to do |
|---|---|
| A column of a type in neither `TEXT_TYPES` nor `INERT_TYPES` | Decide whether it can hold a name, and add it to one |
| A table that cannot be read, or not within the statement timeout | Fix the table or the query time |
| A folder that cannot be read | Fix its permissions |
| A store whose schema has no tables | Fix the store's schema |
| A search that misses a file it had to find | Fix the search before anything is deleted. The files the store's own file fields name are looked for with the candidates |

Each batch (`RETENTION_PURGE_BATCH_SIZE`) is searched for again, in every store, right before it is deleted.
A file written since it was listed is left alone.

## Switching a store on

1. Look at what is there. The command only reads:

   ```bash
   uv run python manage.py report_unreferenced_files --all-tenants
   uv run python manage.py report_unreferenced_files --tenant <schema> --names
   ```

2. Let the sweep run with the setting off. Each run logs one line per store (logger
   `core.unreferenced_files`) with the file, unreferenced and past-grace counts. The grace period runs
   meanwhile.
3. Turn `UNREFERENCED_FILES_DELETE_ENABLED` on for the store. The same line then says how many files and
   bytes were deleted.

## Profile photos

The photo of a deleted account, and one an account replaced, is recorded as a `user.PhotoRemoval`. It is
removed within a day, and its cached copies ten minutes after the file, whatever the store's setting
([GDPR erasure](gdpr-erasure.md)).

- Only other accounts are asked whether they show the file, never the store's texts. A person's photo goes
  even when a text still links it.
- While a photo is recorded, the record names the file, so this sweep leaves it alone.
- The sweep still finds files in `uploads/users/` that no record names, such as an upload whose save rolled
  back. `manage.py remove_orphaned_profile_photos` removes those at once.

## Adding a file field

- A new public file field uploads below `uploads/` with `upload_to=UniqueUploadTo("uploads/<folder>")`
  ([image uploads](image-uploads.md)) and is covered as it is.
- A document that must be kept (an invoice, anything a customer sent) uses a private storage.
- `test_every_file_field_is_swept_or_private` fails until the new field is in one of the two groups.
