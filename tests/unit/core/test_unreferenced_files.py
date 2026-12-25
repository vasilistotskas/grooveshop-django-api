"""The sweep of uploaded files nothing references (``core.unreferenced_files``).

Deleting a file that is still in use is the worst it can do, so most of this
is about files that must stay: one test per kind of place a name can be in,
a proof from the models that every such column is read, and the refusals.
The main suite has every table in ``public``, which is then the store's own
schema too; two real stores are in ``tests_mt/test_unreferenced_files.py``.
"""

from __future__ import annotations

import json
import os
import string
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import pytest
from django.apps import apps
from django.conf import settings as project_settings
from django.contrib.admin.models import CHANGE, LogEntry
from django.core.management import CommandError, call_command
from django.db import connection, models
from django.utils import timezone
from extra_settings.models import Setting

from blog.factories.author import BlogAuthorFactory
from blog.factories.post import BlogPostFactory
from blog.models.author import BlogAuthor
from blog.models.post import BlogPost
from builder.factories import (
    BuilderDocumentFactory,
    BuilderVersionFactory,
    MediaAssetFactory,
)
from core import unreferenced_files
from core.db import encrypted_fields
from core.models import UnreferencedFile
from core.tasks import purge_unreferenced_files
from core.unreferenced_files import (
    SweepRefused,
    survey,
    sweep,
    text_columns,
)
from tenant.storage import (
    TenantFileSystemStorage,
    TenantPrivateFileSystemStorage,
)
from tests.utils.staff import store_tenant
from texts.models import TextOverride
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

GRACE = project_settings.UNREFERENCED_FILE_GRACE_DAYS
URL = "https://static.example.com/media/public/"


@pytest.fixture(autouse=True)
def media(tmp_path, settings) -> Path:
    """This test's own media directory; the active store's part of it."""
    settings.MEDIA_ROOT = str(tmp_path / "media")
    store = tmp_path / "media" / connection.schema_name
    (store / "uploads").mkdir(parents=True)
    return store


def _upload(media: Path, name: str, *, age_days: int = GRACE + 30) -> Path:
    path = media / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"picture")
    written = (timezone.now() - timedelta(days=age_days)).timestamp()
    os.utime(path, (written, written))
    return path


def _unreferenced() -> list[str]:
    return sorted(file.name for file in survey().unreferenced)


def _backdate_record(days: int, *, last_seen_days: int = 7) -> None:
    now = timezone.now()
    UnreferencedFile.objects.update(
        first_seen_at=now - timedelta(days=days),
        last_seen_at=now - timedelta(days=last_seen_days),
    )


def _sql(statement: str, params: list | None = None) -> None:
    with connection.cursor() as cursor:
        cursor.execute(statement, params)


# ── every kind of place that keeps a file ───────────────────────────────


def _file_field(name: str) -> None:
    post = BlogPostFactory(image=None)
    BlogPost.objects.filter(pk=post.pk).update(image=name)


def _media_library(name: str) -> None:
    MediaAssetFactory(file=name)


def _rich_text(name: str) -> None:
    post = BlogPostFactory(image=None)
    post.translations.update(body=f'<p>a</p><img src="{URL}{name}" alt="">')


def _rich_text_media_service_url(name: str) -> None:
    post = BlogPostFactory(image=None)
    src = f"/media_stream-image/media/public/{name}/440/247/cover/80.webp"
    post.translations.update(body=f"<img src='{src}'>")


def _builder_draft(name: str) -> None:
    BuilderDocumentFactory(draft={"sections": {"a": {"image": URL + name}}})


def _builder_draft_translation(name: str) -> None:
    BuilderDocumentFactory(draft_i18n={"en": {"a": {"/image": name}}})


def _older_builder_version(name: str) -> None:
    BuilderVersionFactory(data={"sections": {"a": {"image": f"/{name}"}}})


def _history_row(name: str) -> None:
    text = TextOverride.objects.create(
        namespace="n", key="k", language="el", value=f"see {URL}{name}."
    )
    text.value = "nothing"
    text.save()
    assert TextOverride.objects.filter(value__contains=name).count() == 0


def _store_setting(name: str) -> None:
    Setting.objects.create(
        name=f"LOGO_{Setting.objects.count()}",
        value_type=Setting.TYPE_STRING,
        value_string=name,
    )


def _array(name: str) -> None:
    author = BlogAuthorFactory()
    BlogAuthor.objects.filter(pk=author.pk).update(same_as=[URL + name])


def _platform_row(name: str) -> None:
    store_tenant("elsewhere", store_name=f"Shop {URL}{name}")


def _escaped_json_text(name: str) -> None:
    LogEntry.objects.create(
        user=UserAccountFactory(),
        object_repr="x",
        action_flag=CHANGE,
        change_message=json.dumps([{"changed": {"image": name}}]),
    )


def _column_django_no_longer_knows(name: str) -> None:
    _sql("ALTER TABLE blog_blogpost ADD COLUMN retired_cover text")
    BlogPostFactory(image=None)
    _sql("UPDATE blog_blogpost SET retired_cover = %s", [name])


def _table_django_does_not_know(name: str) -> None:
    _sql("CREATE TABLE import_leftover (notes varchar(500))")
    _sql("INSERT INTO import_leftover VALUES (%s)", [name])


def _percent_encoded_twice(name: str) -> None:
    post = BlogPostFactory(image=None)
    once = quote(name, safe="")
    post.translations.update(
        body=f'<a href="https://x.example/?u={quote(once, safe="")}">a</a>'
    )


def _html_escaped(name: str) -> None:
    post = BlogPostFactory(image=None)
    entities = "".join(
        letter if letter in "/." or letter.isascii() else f"&#{ord(letter)};"
        for letter in name
    )
    post.translations.update(body=f"<img src=&quot;{entities}&quot;>")


def _another_case(name: str) -> None:
    post = BlogPostFactory(image=None)
    post.translations.update(body=f"<img src='{name.upper()}'>")


_PLACES: list[Callable[[str], None]] = [
    _file_field,
    _media_library,
    _rich_text,
    _rich_text_media_service_url,
    _builder_draft,
    _builder_draft_translation,
    _older_builder_version,
    _history_row,
    _store_setting,
    _array,
    _platform_row,
    _escaped_json_text,
    _column_django_no_longer_knows,
    _table_django_does_not_know,
    _percent_encoded_twice,
    _html_escaped,
    _another_case,
]


@pytest.mark.parametrize("place", _PLACES, ids=lambda f: f.__name__.strip("_"))
def test_a_file_named_there_is_kept_and_the_one_beside_it_goes(media, place):
    used = _upload(media, "uploads/tinymce/εικόνα-1_aB3.jpg")
    unused = _upload(media, "uploads/tinymce/εικόνα-2_aB3.jpg")
    place("uploads/tinymce/εικόνα-1_aB3.jpg")
    sweep(delete=True)
    _backdate_record(GRACE + 1)

    sweep(delete=True)

    assert used.exists()
    assert not unused.exists()


def test_a_file_two_rows_share_stays_while_one_of_them_does(media):
    file = _upload(media, "uploads/blog/cover.png")
    _file_field("uploads/blog/cover.png")
    _media_library("uploads/blog/cover.png")

    BlogPost.objects.all().delete()

    assert _unreferenced() == []
    assert file.exists()


def test_an_extension_that_begins_another_is_still_found(media):
    # Several, so that no order of looking for them finds each by chance.
    for extension in ("t", "ti", "tif", "tiff", "j", "jp", "jpe", "jpeg"):
        _upload(media, f"uploads/blog/{extension}-used.{extension}")
        _store_setting(f"uploads/blog/{extension}-used.{extension}")
    _upload(media, "uploads/blog/unused.tif")

    assert _unreferenced() == ["uploads/blog/unused.tif"]


def test_a_name_with_its_dot_escaped_is_found(media):
    escapes = [
        "%2E",
        "%2e",
        "\\" + "u002e",
        "&#46;",
        "&#046;",
        "&#x2E;",
        "&period;",
        "&amp;#46;",
    ]
    dots = [
        *escapes,
        *(quote(dot) for dot in escapes),
        *(quote(quote(dot)) for dot in escapes),
        *(quote(dot).lower() for dot in escapes),
    ]
    for number, dot in enumerate(dots):
        _upload(media, f"uploads/blog/cover-{number}-.png")
        _store_setting(f"/uploads/blog/cover-{number}-{dot}png")

    assert _unreferenced() == []


def test_every_character_is_found_in_every_spelling_or_kept():
    """Changing a letter's case can turn it into two characters, one of them
    no letter. Such a name has to be kept, never looked for in vain."""
    surrogates = range(0xD800, 0xE000)
    missed, searchable, in_extensions = [], 0, ""
    for code in range(0x10000):
        letter = chr(code)
        name = f"{letter}a{letter}b{letter}.png"
        if letter == "/" or code in surrogates:
            continue
        if unreferenced_files._key(f"uploads/a.p{letter}g") is not None:
            in_extensions += letter
        key = unreferenced_files._key(f"uploads/{name}")
        if key is None:
            continue
        searchable += 1
        wanted = unreferenced_files._Wanted({key})
        missed += [
            spelled
            for spelled in (
                name,
                json.dumps(name),
                quote(name),
                name.replace(letter, f"&#{ord(letter)};"),
            )
            if wanted.named_in(f"/uploads/{spelled}") != {key}
        ]

    assert searchable > 40_000
    assert missed == []
    # The database compares the extension, by its own rules for case.
    assert set(in_extensions) == {*string.ascii_letters, *string.digits, "."}


def test_letters_that_fold_to_plain_ones_never_cost_a_used_file(media):
    letters = [
        letter
        for letter in map(chr, range(0x80, 0x10000))
        if (folded := unreferenced_files._fold(letter)).isascii()
        and folded.isalnum()
    ]
    extensions = [
        _upload(media, f"uploads/blog/{ord(letter)}.x{letter}")
        for letter in letters
    ]
    stems = [
        _upload(media, f"uploads/blog/{letter}{ord(letter)}.png")
        for letter in letters
    ]
    for file in (*extensions, *stems):
        _store_setting(f"/uploads/blog/{file.name}")
    # A row's own file field too: the sweep must not stop because of it.
    _file_field(f"uploads/blog/{extensions[0].name}")
    unused = _due(media)

    result = sweep(delete=True)

    assert len(letters) == 11
    assert all(file.exists() for file in (*extensions, *stems))
    assert not unused.exists()
    assert result.unsearchable == len(extensions)


@pytest.mark.parametrize("code", [0x10400, 0x2F800])
def test_a_name_json_spells_with_two_escapes_is_kept(media, code):
    name = f"uploads/blog/a{chr(code)}.png"
    _upload(media, name)
    _escaped_json_text(name)

    assert [file.name for file in survey().unsearchable] == [name]
    assert _unreferenced() == []


def test_a_name_with_a_separate_accent_is_found(media):
    name = f"uploads/blog/cafe{chr(0x301)}.png"
    _upload(media, name)
    _store_setting(name.replace(f"e{chr(0x301)}", "é"))

    found = survey()

    assert (found.unreferenced, found.unsearchable) == ([], [])


def test_a_used_file_whose_letter_falls_apart_is_kept(media):
    file = _upload(media, "uploads/blog/İstanbul.png")
    _file_field("uploads/blog/İstanbul.png")
    sweep(delete=True)
    _backdate_record(GRACE + 1)

    result = sweep(delete=True)

    assert file.exists()
    assert (result.unsearchable, result.unreferenced) == (1, 0)


def test_a_name_that_cannot_be_looked_for_is_kept(media):
    odd = _upload(media, "uploads/blog/my photo (1).png")
    bare = _upload(media, "uploads/blog/README")

    found = survey()

    assert found.unreferenced == []
    assert sorted(file.name for file in found.unsearchable) == [
        "uploads/blog/README",
        "uploads/blog/my photo (1).png",
    ]
    sweep(delete=True)
    assert odd.exists()
    assert bare.exists()


# ── the enumeration is complete ─────────────────────────────────────────


def _concrete_columns():
    for model in apps.get_models(include_auto_created=True):
        if model._meta.proxy or not model._meta.managed:
            continue
        for column in model._meta.concrete_fields:
            yield model, column


def test_every_text_column_of_every_model_is_read():
    read = text_columns(connection.schema_name)

    missed = [
        f"{model._meta.label}.{column.name}"
        for model, column in _concrete_columns()
        if model is not UnreferencedFile
        and (column.db_type(connection) or "").startswith(
            ("varchar", "text", "jsonb", "char")
        )
        and column.column not in read.get(model._meta.db_table, [])
    ]

    assert missed == []


def test_every_file_field_is_swept_or_private():
    """A new file field belongs to one of these, decided here."""
    swept, private, neither = [], [], []
    for model, column in _concrete_columns():
        if not isinstance(column, models.FileField):
            continue
        label = f"{model._meta.label}.{column.name}"
        if isinstance(column.storage, TenantPrivateFileSystemStorage):
            private.append(label)
        elif column.generate_filename(model(), "a.png").startswith("uploads/"):
            swept.append(label)
        else:
            neither.append(label)

    assert sorted(private) == [
        "contact.ContactAttachment.file",
        "order.Expense.attachment",
        "order.Invoice.document_file",
        "order.RetailCredit.document_file",
        "product.CatalogueImport.report",
        "product.CatalogueJob.file",
    ]
    # django-extra-settings' own folders: no declared setting holds a file.
    assert sorted(neither) == [
        "extra_settings.Setting.value_file",
        "extra_settings.Setting.value_image",
    ]
    assert not {
        entry["type"] for entry in project_settings.EXTRA_SETTINGS_DEFAULTS
    } & {"file", "image"}
    assert sorted(swept) == [
        "blog.BlogCategory.image",
        "blog.BlogPost.image",
        "builder.MediaAsset.file",
        "country.Country.image_flag",
        "loyalty.LoyaltyTier.icon",
        "pay_way.PayWay.icon",
        "product.ProductCategoryImage.image",
        "product.ProductImage.image",
        "shipping.ShippingProvider.logo",
        "shipping.ShippingProvider.logo_pickup_point",
        "user.UserAccount.image",
    ]


def test_only_a_stores_credentials_are_encrypted():
    """The one kind of text the sweep reads without understanding it."""
    encrypted = {
        model._meta.label
        for model, column in _concrete_columns()
        if type(column).__module__ == encrypted_fields.__name__
    }

    assert encrypted == {"tenant.Tenant"}


# ── when it refuses ─────────────────────────────────────────────────────


def _due(media: Path, name: str = "uploads/blog/old.png") -> Path:
    """A file the next sweep would delete."""
    file = _upload(media, name)
    sweep(delete=False)
    _backdate_record(GRACE + 1)
    return file


def test_a_column_of_an_unknown_type_stops_the_sweep(media):
    file = _due(media)
    _sql("CREATE TABLE packed (contents bytea)")

    with pytest.raises(SweepRefused, match=r"public\.packed\.contents \(bytea"):
        sweep(delete=True)

    assert file.exists()


def test_a_search_that_misses_a_known_reference_stops_the_sweep(media):
    file = _due(media)
    _file_field("uploads/blog/used.png")
    real = unreferenced_files._Wanted.named_in

    def miss_one(wanted, text):
        return real(wanted, text) - {"used.png"}

    with (
        patch.object(unreferenced_files._Wanted, "named_in", miss_one),
        pytest.raises(
            SweepRefused, match=r"missed 1 of .* \(blog\.BlogPost\.image\)"
        ),
    ):
        sweep(delete=True)

    assert file.exists()


def test_a_row_changed_during_the_search_is_no_missed_reference(media):
    file = _due(media)
    _file_field("uploads/blog/used.png")
    real = unreferenced_files._texts

    def change_the_row_first(schema, pattern):
        BlogPost.objects.update(image=None)
        return real(schema, pattern)

    with patch.object(unreferenced_files, "_texts", change_the_row_first):
        sweep(delete=True)

    assert not file.exists()


def test_a_schema_without_tables_stops_the_sweep():
    _sql("CREATE SCHEMA hollow")

    with pytest.raises(SweepRefused, match="hollow has no table"):
        text_columns("hollow")


def test_a_folder_that_cannot_be_read_stops_the_sweep(media):
    file = _due(media)
    locked = media / "uploads" / "users"
    locked.mkdir()
    real = os.scandir

    def scandir(path):
        if Path(path) == locked:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    with patch("os.scandir", scandir), pytest.raises(PermissionError):
        sweep(delete=True)

    assert file.exists()


def test_uploads_that_are_a_link_are_not_swept(media, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    kept = _upload(elsewhere, "blog/old.png")
    (media / "uploads").rmdir()
    (media / "uploads").symlink_to(elsewhere)

    with pytest.raises(SweepRefused, match="link"):
        sweep(delete=True)

    assert kept.exists()


def test_private_files_inside_the_uploads_stop_the_sweep(media, settings):
    settings.PRIVATE_MEDIA_ROOT = str(media / "uploads" / "private")

    with pytest.raises(SweepRefused, match="PRIVATE_MEDIA_ROOT"):
        sweep(delete=True)


def test_only_the_stores_own_uploads_are_in_reach(media, tmp_path):
    target = _upload(tmp_path, "outside.png")
    link = media / "uploads" / "blog" / "link.png"
    link.parent.mkdir()
    link.symlink_to(target)
    written = target.stat().st_mtime
    os.utime(link, (written, written), follow_symlinks=False)
    due = _due(media)
    invoice = _upload(
        Path(TenantPrivateFileSystemStorage().location), "invoices/1.pdf"
    )
    export = _upload(tmp_path / "media_private", "_gdpr_exports/public/a.json")
    beside = _upload(media, "files/manual.pdf")
    other_store = _upload(media.parent / "other", "uploads/blog/old.png")

    sweep(delete=True)

    assert not due.exists()
    for kept in (invoice, export, beside, other_store, target):
        assert kept.exists()
    assert link.is_symlink()


# ── the grace period ────────────────────────────────────────────────────


def test_the_grace_outlasts_every_dump_that_can_be_restored():
    weekly_offsite_copies = 4
    assert (
        project_settings.UNREFERENCED_FILE_GRACE_DAYS
        > project_settings.DATABASE_DUMP_RETENTION_DAYS
        + 7 * weekly_offsite_copies
    )


def test_a_file_just_found_unreferenced_waits_however_old_it_is(media):
    file = _upload(media, "uploads/blog/old.png", age_days=2000)

    result = sweep(delete=True)

    assert (result.unreferenced, result.due, result.deleted) == (1, 0, 0)
    assert file.exists()


@pytest.mark.parametrize(
    ("days", "kept"), [(GRACE - 1, True), (GRACE + 1, False)]
)
def test_the_boundary(media, days, kept):
    file = _upload(media, "uploads/blog/old.png")
    sweep(delete=True)
    _backdate_record(days)

    result = sweep(delete=True)

    assert file.exists() is kept
    assert result.deleted == (0 if kept else 1)
    assert result.deleted_bytes == (0 if kept else len(b"picture"))


def test_a_file_used_again_starts_a_new_grace(media):
    file = _due(media)
    post = BlogPostFactory(image=None)
    BlogPost.objects.filter(pk=post.pk).update(image="uploads/blog/old.png")
    sweep(delete=True)
    assert not UnreferencedFile.objects.exists()
    BlogPost.objects.filter(pk=post.pk).update(image=None)

    sweep(delete=True)

    assert file.exists()


def test_a_file_nobody_watched_for_weeks_starts_a_new_grace(media):
    file = _due(media)
    _backdate_record(GRACE + 60, last_seen_days=16)

    sweep(delete=True)

    assert file.exists()


def test_a_new_file_under_a_freed_name_has_its_own_grace(media):
    _due(media)
    file = _upload(media, "uploads/blog/old.png", age_days=1)

    result = sweep(delete=True)

    assert (result.due, result.deleted) == (0, 0)
    assert file.exists()


def test_a_reference_made_during_the_sweep_keeps_the_file(media):
    file = _due(media)
    real = unreferenced_files._record

    def record_then_use_it(names, now):
        since = real(names, now)
        _file_field("uploads/blog/old.png")
        return since

    with patch.object(unreferenced_files, "_record", record_then_use_it):
        result = sweep(delete=True)

    assert (result.due, result.deleted) == (0, 0)
    assert file.exists()
    # And its grace starts again when that reference goes.
    assert not UnreferencedFile.objects.exists()


def test_a_file_written_again_during_the_sweep_is_kept(media):
    file = _due(media)
    real = unreferenced_files._unnamed

    def write_after_the_last_read(files, *, in_every_store):
        unnamed = real(files, in_every_store=in_every_store)
        if in_every_store:
            _upload(media, "uploads/blog/old.png", age_days=0)
        return unnamed

    with patch.object(
        unreferenced_files, "_unnamed", write_after_the_last_read
    ):
        result = sweep(delete=True)

    assert (result.due, result.deleted) == (1, 0)
    assert file.exists()


# ── deleting ────────────────────────────────────────────────────────────


def test_a_backlog_goes_in_batches_each_checked_first(media, settings):
    settings.RETENTION_PURGE_BATCH_SIZE = 2
    files = [_upload(media, f"uploads/blog/old-{n}.png") for n in range(5)]
    sweep(delete=False)
    _backdate_record(GRACE + 1)
    real = unreferenced_files._unnamed
    checked: list[int] = []

    def counted(files, *, in_every_store):
        if in_every_store:
            checked.append(len(files))
        return real(files, in_every_store=in_every_store)

    with patch.object(unreferenced_files, "_unnamed", counted):
        result = sweep(delete=True)

    assert checked == [2, 2, 1]
    assert result.deleted == 5
    assert not any(file.exists() for file in files)


def test_a_failed_delete_reports_what_was_deleted_before_it(media, caplog):
    _due(media, "uploads/blog/a.png")
    _due(media, "uploads/blog/b.png")
    real = TenantFileSystemStorage.delete
    calls: list[str] = []

    def fail_on_the_second(storage, name):
        calls.append(name)
        if len(calls) == 2:
            raise PermissionError(13, "Permission denied")
        real(storage, name)

    with (
        patch.object(TenantFileSystemStorage, "delete", fail_on_the_second),
        caplog.at_level("INFO", logger="core.unreferenced_files"),
        pytest.raises(PermissionError),
    ):
        sweep(delete=True)

    assert "1 deleted (7 bytes)" in caplog.records[-1].getMessage()


def test_it_only_reports_until_the_store_switches_it_on(media):
    file = _due(media)

    reported = purge_unreferenced_files()

    assert reported == {
        "files": 1,
        "unreferenced": 1,
        "unsearchable": 0,
        "due": 1,
        "due_bytes": 7,
        "deleted": 0,
        "deleted_bytes": 0,
    }
    assert file.exists()

    Setting.objects.update_or_create(
        name="UNREFERENCED_FILES_DELETE_ENABLED",
        defaults={"value_type": Setting.TYPE_BOOL, "value_bool": True},
    )

    assert purge_unreferenced_files()["deleted"] == 1
    assert not file.exists()


# ── the read-only report ────────────────────────────────────────────────


def _report(*args: str) -> None:
    # The suite's store is ``public``, which the command refuses to act on.
    with patch(
        "core.management.commands.report_unreferenced_files.Command"
        ".require_tenant_scope",
        False,
    ):
        call_command("report_unreferenced_files", *args)


def test_the_report_counts_by_folder_and_changes_nothing(media, capsys):
    file = _upload(media, "uploads/blog/old.png")
    _upload(media, "uploads/blog/used.png")
    _upload(media, "uploads/users/odd name.png")
    _store_setting("uploads/blog/used.png")

    _report("--names")

    out = capsys.readouterr().out
    assert "uploads/blog: 1 of 2 file(s) unreferenced, 0.0 MiB" in out
    assert "        uploads/blog/old.png\n" in out
    assert "used.png" not in out
    assert "uploads/users: 0 of 1 file(s) unreferenced" in out
    assert "total: 1 of 3 file(s) unreferenced, 0.0 MiB; 1 kept" in out
    assert file.exists()
    assert not UnreferencedFile.objects.exists()


def test_the_report_fails_when_a_store_could_not_be_read(media, capsys):
    _upload(media, "uploads/blog/old.png")
    _sql("CREATE TABLE packed (contents bytea)")

    with pytest.raises(CommandError, match="Not read: public"):
        _report()

    assert "public.packed.contents (bytea)" in capsys.readouterr().err
