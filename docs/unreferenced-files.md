# Uploaded files nothing uses

Django never deletes a `FileField`'s file when the field is given another file
or its row is deleted. One weekly sweep removes such files, in every store that
switches it on, by one rule for every public upload. Profile photos are the one
exception: erasure owes their removal, so they do not wait for it (below).

Source: `src/core/unreferenced_files.py` (`survey`, `sweep`),
`src/core/models.py` (`UnreferencedFile`), `src/core/tasks.py`
(`purge_unreferenced_files`), `src/tenant/tasks.py`
(`fanout_purge_unreferenced_files`), `src/settings/schedule.py`
(`purge-unreferenced-files`, Sunday 05:00),
`src/core/management/commands/report_unreferenced_files.py`.

## The rule

A file below `MEDIA_ROOT/<store>/uploads/` is deleted when all of these hold:

1. No row of the store, of the platform (`public`) or of any other store names
   it.
2. Every weekly check for `UNREFERENCED_FILE_GRACE_DAYS` (60) has found that so,
   and the file itself is at least that old.
3. The store setting `UNREFERENCED_FILES_DELETE_ENABLED` is on. It is **off** by
   default, and the sweep then only records and counts.

Deleting on `post_delete` was the alternative. It was not taken because rows
share files (a library image used as a post's cover, an image pasted into three
texts, an older version of a page), so the check it needs is this same search
through every table, inside a request.

## What counts as a reference

The database's own catalogue is read, never a list of fields: every column of
every table in the schema whose type can hold text (`varchar`, `text`, `jsonb`
and arrays of them). So these are covered with no code naming them:

| Where a name can be | Examples |
|---|---|
| File columns, and rows that share a file | `ProductImage.image`, `MediaAsset.file` |
| Rich text and other translations | `BlogPostTranslation.body`, `PayWayTranslation.instructions` |
| Page-builder JSON | drafts, their translations, every kept version, preview links, rewrite backups |
| History tables | `HistoricalTextOverride`, `django_admin_log` |
| Settings and store texts | `extra_settings_setting`, `TextOverride` |
| The platform's row of the store | `tenant_tenant` |
| Columns and tables Django no longer knows | a column a release took out of state (`docs/migrations.md`) |

A reference is the file's **own name** (`cover_aB3.jpg`) anywhere in the value,
in any letter case, after undoing JSON escapes, HTML entities and percent
encoding as many times as they were applied. Its folder is not compared, so the
same name in another folder keeps the file. That errs on the side of keeping.
In another store's rows the name counts only in a row that also spells this
store's schema, which every URL of its files does.

A file whose name has other characters than letters, digits, `.`, `_` and `-`,
or no extension, cannot be looked for reliably. Nor can one with a letter that
turns into two characters when its case is changed, one of them no letter
(`İstanbul.png`), a rare one past U+FFFF, which JSON spells as two, or an
extension that is not plain ASCII (`photo.ſvg`), which PostgreSQL compares by
other rules. Such files are always kept, and counted.

## The grace period

It counts from when the last reference went (`UnreferencedFile.first_seen_at`),
not from the upload: an old image replaced yesterday is still in cached pages,
in sent emails, and in the dumps. It is longer than the oldest database dump
that can be restored (`DATABASE_DUMP_RETENTION_DAYS` plus four weekly off-site
copies, 35 days), since a restored database names the files of its own date;
`tests/unit/core/test_unreferenced_files.py` holds the two together.

It is sampled, not watched: a sweep looks once a week. It starts again when a
sweep finds the file named, and when no sweep looked for more than 15 days. A
file named again and released between two sweeps keeps its first date.

After the grace, an email sent long ago that links the image shows a broken
picture. The media service and the CDN may go on serving renditions they made
from the file until those expire.

## Profile photos

The photo of a deleted account, and one an account replaced, is recorded as a
`user.PhotoRemoval` and removed within a day, its cached copies ten minutes
after the file, whether the store's setting is on or off ([`docs/gdpr-erasure.md`](gdpr-erasure.md)).
Only other accounts are asked whether they show the file, never the texts of the
store: a person's photo goes even when a text still links it. While a photo is
recorded, its record names the file, so this sweep leaves it alone.

What stays for the sweep in `uploads/users/` is what no record names: an upload
whose save was rolled back, or a photo left behind before the removals were
recorded. `manage.py remove_orphaned_profile_photos` removes those at once.

## What it never touches

- **Private files**: invoices, receipts, expense attachments, contact
  attachments, data exports, catalogue files and store exports live under
  `tenant.storage.private_media_root()`, which the sweep never opens. If that
  root and the uploads ever overlap, it refuses to run.
- Anything outside `uploads/`, database dumps among it, and the platform's own
  `public` folder (the fan-out reaches stores only).
- Links: a link inside `uploads/` is not followed, and an `uploads/` that is a
  link itself is refused.

## When it refuses

The sweep deletes nothing it has not proven unreferenced, so each of these ends
it with an error, and the task fails in the log:

- a column of a type that is in neither `TEXT_TYPES` nor `INERT_TYPES`. Decide
  whether that type can hold a name and add it to one of the two;
- a table that cannot be read, or not within the statement timeout;
- a folder that cannot be read;
- a store whose schema has no tables;
- a search that misses a file it had to find. What the store's own file fields
  name is looked for in every read together with the candidates, so a fault in
  the search shows before anything is deleted.

Every batch (`RETENTION_PURGE_BATCH_SIZE`) is searched for again, in every
store, right before it is deleted, and a file written since it was listed is
left alone.

## Switching a store on

1. Look at what is there. The command only reads:

   ```bash
   uv run python manage.py report_unreferenced_files --all-tenants
   uv run python manage.py report_unreferenced_files --tenant <schema> --names
   ```

2. Let the sweep run with the setting off. Each run logs one line per store
   (logger `core.unreferenced_files`) with the files, those unreferenced and
   those past the grace period. The grace period runs meanwhile.
3. Set `UNREFERENCED_FILES_DELETE_ENABLED` on for the store. The same line then
   says how many files and bytes were deleted.

## Adding a file field

A new public file field uploads below `uploads/` with
`upload_to=UniqueUploadTo("uploads/<folder>")`
([`docs/image-uploads.md`](image-uploads.md)) and is covered as it is. A
document that has to be kept (an invoice, anything a customer sent) uses a
private storage. `test_every_file_field_is_swept_or_private` fails until the new
field is listed under one of the two.
