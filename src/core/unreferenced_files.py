"""Remove the uploaded files nothing shows any more.

Django never deletes a ``FileField``'s file when the field is given another
one or its row goes, so every replaced or deleted image stays in storage.
One rule covers every public upload, whatever wrote it
(``docs/unreferenced-files.md``): a file under ``MEDIA_ROOT/<store>/uploads/``
is removed once every weekly check for ``UNREFERENCED_FILE_GRACE_DAYS`` found
that no row names it, and only while the store's ``UNREFERENCED_FILES_DELETE_ENABLED`` is on.

**What counts as a reference is read from the database, not from a list of
fields.** Rows share files, and a name lives in far more than file columns:
rich text, page-builder JSON, history tables, settings, columns a release
took out of Django's state. So every column of every table that can hold
text is read, and a column type this module does not know refuses the whole
sweep instead of being skipped.

**A reference is the file's own name, anywhere in the text**, whatever stands
around it: a stored path, an absolute URL, a media-service URL, percent
encoded, HTML or JSON escaped. A chance match keeps a file that could go,
which costs disk; the opposite mistake would break a page.

**The grace period counts from when the file stopped being referenced**
(``core.models.UnreferencedFile``), not from its age: a five-year-old image
replaced yesterday is still in the pages, mails and database dumps of
yesterday.

Private files (invoices, receipts, contact attachments, data exports) live in
another tree (``tenant.storage.private_media_root``) this module never opens.
"""

from __future__ import annotations

import html
import logging
import re
import stat
import unicodedata
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import NoReturn
from urllib.parse import unquote

from django import db
from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from django_tenants.utils import get_public_schema_name

from core.management.commands.media_reference_audit import tenant_file_fields
from core.models import UnreferencedFile
from tenant.models import Tenant
from tenant.storage import TenantFileSystemStorage, private_media_root

logger = logging.getLogger(__name__)

#: The one folder of a store's media directory that is swept. Every public
#: upload is written below it, and the media service serves nothing else.
UPLOADS = "uploads"

#: Column types (of an array, its elements) that can spell a file's name.
TEXT_TYPES = frozenset({"varchar", "text", "jsonb"})
#: Column types that cannot. A type in neither set refuses the sweep.
INERT_TYPES = frozenset(
    {
        "bool",
        "date",
        "float8",
        "inet",
        "int2",
        "int4",
        "int8",
        "interval",
        "numeric",
        "time",
        "timestamptz",
        "uuid",
    }
)

#: Rows read from the database at a time.
_ROWS_PER_READ = 100
#: The sweep is weekly. A file last seen unreferenced longer ago than this was
#: not watched in between and may have been in use, so its grace restarts.
_LONGEST_GAP = timedelta(days=15)

#: A file name that can be looked for: what ``FileField`` and the editor's
#: upload store. Any other name (a space, a bracket) is spelled in too many
#: ways to rule a reference out, so such a file is kept.
_SEARCHABLE = re.compile(r"[-\w.]*[-\w]\.[0-9A-Za-z]+")
#: The last character one JSON escape can spell; a later one takes two.
_LAST_SINGLE_ESCAPE = chr(0xFFFF)
#: A run of the characters a searchable name is made of.
_RUN = re.compile(r"[-\w.]+")
#: In SQL, the dot before an extension, as it is or as the end of an escape
#: (a JSON escape, an HTML entity, either of them percent encoded any number
#: of times). The letters of an extension are plain ASCII, which no encoder
#: escapes.
_DOT = r"(\.|(2e|46|period)(;|%(25)*3b)?)"
_JSON_ESCAPE = re.compile(r"\\+u([0-9a-fA-F]{4})")

_COLUMNS = """
SELECT c.relname, a.attname, COALESCE(e.typname, t.typname)
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_type t ON t.oid = a.atttypid
LEFT JOIN pg_type e ON e.oid = t.typelem AND t.typcategory = 'A'
WHERE n.nspname = %s
  AND c.relkind IN ('r', 'p', 'm', 'f')
  AND a.attnum > 0
  AND NOT a.attisdropped
ORDER BY c.relname, a.attnum
"""


class SweepRefused(Exception):
    """The sweep cannot prove what is unreferenced, so it removes nothing."""


@dataclass(frozen=True, slots=True)
class StoredFile:
    """One upload of the active store. ``name`` is relative to its media
    directory (``uploads/blog/a.png``), as a ``FileField`` stores it."""

    name: str
    size: int
    modified: datetime

    @property
    def folder(self) -> str:
        return self.name.rpartition("/")[0]


@dataclass(frozen=True, slots=True)
class Survey:
    """The active store's uploads and which of them no row names."""

    files: list[StoredFile]
    unreferenced: list[StoredFile]
    #: Kept because their names cannot be looked for (``_key``).
    unsearchable: list[StoredFile]


@dataclass(slots=True)
class SweepResult:
    files: int = 0
    unreferenced: int = 0
    unsearchable: int = 0
    #: Unreferenced for the whole grace period, in every store.
    due: int = 0
    due_bytes: int = 0
    deleted: int = 0
    deleted_bytes: int = 0


# ── the files ───────────────────────────────────────────────────────────


def _uploads_root() -> Path:
    """The active store's uploads folder, or refuse one that is not its own."""
    root = Path(TenantFileSystemStorage().location, UPLOADS)
    own = (
        Path(settings.MEDIA_ROOT).resolve()
        / db.connection.schema_name
        / UPLOADS
    )
    private = Path(private_media_root()).resolve()
    if root.resolve() != own:
        raise SweepRefused(
            f"{root} is a link to somewhere else: the sweep only reads the "
            "store's own uploads folder."
        )
    if private.is_relative_to(own) or own.is_relative_to(private):
        raise SweepRefused(
            f"The private files ({private}) and the uploads ({own}) share a "
            "folder: set PRIVATE_MEDIA_ROOT outside MEDIA_ROOT."
        )
    return root


def _raise(error: OSError) -> NoReturn:
    raise error


def stored_files() -> list[StoredFile]:
    """Every regular file below the active store's uploads folder. A folder
    that cannot be read raises; a link is not followed."""
    root = _uploads_root()
    if not root.exists():
        return []
    found = []
    for folder, _folders, names in root.walk(on_error=_raise):
        for name in names:
            path = folder / name
            try:
                status = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(status.st_mode):
                continue
            found.append(
                StoredFile(
                    name=path.relative_to(root.parent).as_posix(),
                    size=status.st_size,
                    modified=datetime.fromtimestamp(status.st_mtime, UTC),
                )
            )
    return found


# ── the references ──────────────────────────────────────────────────────


def _fold(text: str) -> str:
    """``text`` with case and accent composition made alike."""
    folded = unicodedata.normalize("NFC", text).casefold()
    return unicodedata.normalize("NFC", folded)


def _spellings(text: str) -> Iterator[str]:
    """``text`` as stored, then with one more layer of escaping undone each
    time (JSON escapes, HTML entities, percent encoding) until none is
    left."""
    yield text
    while True:
        plain = _JSON_ESCAPE.sub(lambda m: chr(int(m[1], 16)), text)
        plain = unquote(html.unescape(plain))
        if plain == text:
            return
        text = plain
        yield text


def _key(name: str) -> str | None:
    """What a file's name is looked for as: its own name, folded. ``None``
    when it cannot be looked for.

    The folded name is judged, because folding can turn one letter into two
    characters, one of them no letter. The extension is judged as written:
    PostgreSQL picks the rows by it, and a letter that folds to a plain one
    here (the long s, the Kelvin sign) is another letter there.
    """
    base = name.rpartition("/")[2]
    key = _fold(base)
    if (
        _SEARCHABLE.fullmatch(key)
        and base.rpartition(".")[2].isascii()
        and max(base) <= _LAST_SINGLE_ESCAPE
    ):
        return key
    return None


@dataclass(slots=True)
class _Wanted:
    """The base names looked for, and what finding them needs."""

    keys: set[str]
    extensions: set[str] = field(init=False)
    longest: int = field(init=False)

    def __post_init__(self) -> None:
        self.extensions = {key.rpartition(".")[2] for key in self.keys}
        self.longest = max(map(len, self.keys), default=0)

    def named_in(self, text: str) -> set[str]:
        """The keys that appear in ``text``, in any spelling, wherever."""
        return {
            key
            for spelling in _spellings(text)
            for run in _RUN.findall(_fold(spelling))
            for key in self._in_run(run)
        }

    def _in_run(self, run: str) -> Iterator[str]:
        dot = run.find(".")
        while dot != -1:
            # Every extension at every dot: one can begin another
            # (``tif``, ``tiff``).
            for extension in self.extensions:
                if not run.startswith(extension, dot + 1):
                    continue
                end = dot + 1 + len(extension)
                for start in range(max(0, end - self.longest), dot):
                    if run[start:end] in self.keys:
                        yield run[start:end]
            dot = run.find(".", dot + 1)


def text_columns(schema: str) -> dict[str, list[str]]:
    """Every column of ``schema`` that can hold a file's name, by table.

    From the database's own catalogue, so a table or column Django does not
    know (one a release took out of its state) is read too. Leaves out the
    sweep's own record of unreferenced names. ``SweepRefused`` for a schema
    with nothing to read, or a column of a type nobody has classified.
    """
    with db.connection.cursor() as cursor:
        cursor.execute(_COLUMNS, [schema])
        columns = cursor.fetchall()
    if not columns:
        raise SweepRefused(f"The schema {schema} has no table to read.")
    unknown = sorted(
        f"{schema}.{table}.{column} ({kind})"
        for table, column, kind in columns
        if kind not in TEXT_TYPES | INERT_TYPES
    )
    if unknown:
        raise SweepRefused(
            "Can these columns name a file? Add their type to TEXT_TYPES or "
            f"INERT_TYPES (core.unreferenced_files): {', '.join(unknown)}"
        )
    own_record = (get_public_schema_name(), UnreferencedFile._meta.db_table)
    tables: dict[str, list[str]] = {}
    for table, column, kind in columns:
        if kind in TEXT_TYPES and (schema, table) != own_record:
            tables.setdefault(table, []).append(column)
    return tables


def _texts(schema: str, pattern: str) -> Iterator[str]:
    """Every value of ``schema`` in a row where one matches ``pattern``.

    Each table is read in a transaction of its own, so none stays locked
    against a deploy's ``ALTER TABLE`` while the others are read. A table
    that cannot be read, or not within the statement timeout, raises.
    """
    quote = db.connection.ops.quote_name
    for table, columns in text_columns(schema).items():
        values = [f"{quote(column)}::text" for column in columns]
        query = (
            f"SELECT {', '.join(values)} "
            f"FROM {quote(schema)}.{quote(table)} "
            f"WHERE {' OR '.join(f'{value} ~* %s' for value in values)}"
        )
        with transaction.atomic(), db.connection.chunked_cursor() as cursor:
            cursor.execute(query, [pattern] * len(values))
            while rows := cursor.fetchmany(_ROWS_PER_READ):
                for row in rows:
                    yield from filter(None, row)


def _own_schemas() -> list[str]:
    """The active store's schema and the platform's, whose rows (the store's
    ``Tenant`` among them) may name its files."""
    return list(
        dict.fromkeys([db.connection.schema_name, get_public_schema_name()])
    )


def _other_schemas() -> list[str]:
    """Every other store whose schema has tables: a text pasted from one
    store's editor into another's still shows the first one's images."""
    own = _own_schemas()
    with db.connection.cursor() as cursor:
        cursor.execute("SELECT DISTINCT schemaname FROM pg_tables")
        filled = {name for (name,) in cursor.fetchall()}
    return [
        schema
        for schema in Tenant.objects.order_by("schema_name").values_list(
            "schema_name", flat=True
        )
        if schema in filled and schema not in own
    ]


def _known_references() -> dict[str, str]:
    """What the store's own file fields name now, as it is looked for, and
    the field."""
    return {
        key: f"{model._meta.label}.{column.name}"
        for model, columns in tenant_file_fields()
        for column in columns
        for name in model._base_manager.order_by().values_list(
            column.name, flat=True
        )
        if name and (key := _key(name)) is not None
    }


def _unnamed(
    files: Collection[StoredFile], *, in_every_store: bool
) -> list[StoredFile]:
    """The ``files`` no row names: of this store and the platform, and with
    ``in_every_store`` of any other store too. Never one whose name cannot
    be looked for.

    Every read proves itself: what the store's file fields name is looked for
    along with ``files``, and ``SweepRefused`` ends a read that misses one.
    """
    key_of = {
        file.name: key for file in files if (key := _key(file.name)) is not None
    }
    if not key_of:
        return []
    known = _known_references()
    wanted = _Wanted({*key_of.values(), *known})
    named: set[str] = set()
    extensions = "|".join(sorted(wanted.extensions))
    for schema in _own_schemas():
        for text in _texts(schema, rf"{_DOT}({extensions})"):
            named |= wanted.named_in(text)
    if missed := known.keys() - named:
        # Unless the row changed while the others were read.
        missed &= _known_references().keys()
    if missed:
        fields = ", ".join(sorted({known[key] for key in missed}))
        raise SweepRefused(
            f"The search missed {len(missed)} of the {len(known)} files the "
            f"store's own rows name ({fields}), so it cannot tell what is "
            "unused. Find out why (core.unreferenced_files) before it deletes."
        )
    if in_every_store:
        # A URL of this store's file spells this store's schema, and a slash
        # after it, plain or encoded: not the start of a longer schema.
        this_store = rf"{re.escape(db.connection.schema_name)}(?![a-z0-9_])"
        for schema in _other_schemas():
            for text in _texts(schema, this_store):
                named |= wanted.named_in(text)
    return [
        file
        for file in files
        if file.name in key_of and key_of[file.name] not in named
    ]


def survey(*, in_every_store: bool = False) -> Survey:
    """What the active store has stored and what no row names. Reads only."""
    files = stored_files()
    return Survey(
        files=files,
        unreferenced=_unnamed(files, in_every_store=in_every_store),
        unsearchable=[file for file in files if _key(file.name) is None],
    )


# ── the sweep ───────────────────────────────────────────────────────────


def _own_record() -> QuerySet[UnreferencedFile]:
    return UnreferencedFile.objects.filter(
        schema_name=db.connection.schema_name
    )


def _forget(names: Collection[str]) -> None:
    for batch in batched(names, settings.RETENTION_PURGE_BATCH_SIZE):
        _own_record().filter(name__in=batch).delete()


def _record(names: Iterable[str], now: datetime) -> dict[str, datetime]:
    """Keep the store's record of unreferenced names equal to ``names``, and
    answer since when each one has been unreferenced."""
    names = set(names)
    rows = _own_record()
    with transaction.atomic():
        rows.filter(last_seen_at__lt=now - _LONGEST_GAP).delete()
        known = set(rows.values_list("name", flat=True))
        _forget(known - names)
        rows.update(last_seen_at=now)
        UnreferencedFile.objects.bulk_create(
            [
                UnreferencedFile(
                    schema_name=db.connection.schema_name,
                    name=name,
                    first_seen_at=now,
                    last_seen_at=now,
                )
                for name in sorted(names - known)
            ],
            batch_size=settings.RETENTION_PURGE_BATCH_SIZE,
            ignore_conflicts=True,
        )
        return dict(rows.values_list("name", "first_seen_at"))


def _delete(files: Iterable[StoredFile], result: SweepResult) -> None:
    """Delete ``files`` from the active store's uploads, but not one that
    was written again since it was listed."""
    storage = TenantFileSystemStorage()
    listed = {file.name: file for file in stored_files()}
    for file in files:
        if listed.get(file.name) != file:
            continue
        storage.delete(file.name)
        result.deleted += 1
        result.deleted_bytes += file.size


def sweep(*, delete: bool) -> SweepResult:
    """Record which of the active store's uploads no row names, and with
    ``delete`` remove those unreferenced for the whole grace period.

    Each batch is looked for again, in every store, right before it is
    deleted: that read, not the first, is what a deletion rests on.
    ``SweepRefused`` or a database error in any read ends the sweep there.
    """
    now = timezone.now()
    cutoff = now - timedelta(days=settings.UNREFERENCED_FILE_GRACE_DAYS)
    found = survey()
    result = SweepResult(
        files=len(found.files),
        unreferenced=len(found.unreferenced),
        unsearchable=len(found.unsearchable),
    )
    since = _record((file.name for file in found.unreferenced), now)
    waited = [
        file
        for file in found.unreferenced
        # Its own date too: a name can be freed and used again.
        if since[file.name] <= cutoff and file.modified <= cutoff
    ]
    try:
        for batch in batched(waited, settings.RETENTION_PURGE_BATCH_SIZE):
            due = _unnamed(batch, in_every_store=True)
            result.due += len(due)
            result.due_bytes += sum(file.size for file in due)
            # Named after all, by another store or since the first read: its
            # grace period starts again when that goes.
            _forget({file.name for file in batch} - {f.name for f in due})
            if delete:
                _delete(due, result)
    finally:
        # Also when a batch fails: what was deleted before it stays deleted.
        logger.info(
            "Unreferenced uploads of %s: %s of %s files, %s past the grace "
            "period (%s bytes), %s deleted (%s bytes), %s kept unread "
            "(names that cannot be looked for)",
            db.connection.schema_name,
            result.unreferenced,
            result.files,
            result.due,
            result.due_bytes,
            result.deleted,
            result.deleted_bytes,
            result.unsearchable,
        )
    return result
