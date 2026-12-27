"""Two page types of the storefront become pages of the store.

``what-is-microlearning`` and ``why-microlearning`` were page types of one
design. The storefront drops them and serves both at the same addresses as
pages the store made, so their documents are ``page:<name>``. Under
``template:<name>`` a visitor would still get them, and no save of them would
pass (``unknown_template``). This runs before that storefront is live: the one
before it draws and edits a ``page:`` of a page type's name as well.

The key is on the document, in every release (a rollback points at it again),
in the publishes that wait, in the share links and in the current release's
reference index, and on the answers to a form that stood on the page. The page
texts are rebuilt after every release of Django whose block lists moved
(``rebuild_page_text --stale``).

The release before this one still serves while it runs. Every writer of a
release copies the one before it, so the store's release sequence is taken
first, as each of them does (``publishing.lock_release_sequence``): a publish
of another page is over before the releases are read, or waits and copies the
new key. A schedule and a share link are made under the lock of the document
they name, which is the first row this changes.

No store has a page under either name, and none can make one: it is a page
type's until the storefront drops it (``Catalogue.takes_page``). Were there one,
the key is unique, so the run stops with that key and nothing is moved.
"""

from django.db import migrations

NAMES = ("what-is-microlearning", "why-microlearning")


def _rename_in(rows, columns, old, new):
    """Move the key *old* to *new* in the JSON objects *columns* of *rows*,
    each keyed by document."""
    for row in rows.filter(**{f"{columns[0]}__has_key": old}).iterator():
        moved = {}
        for column in columns:
            held = dict(getattr(row, column))
            if old in held:
                held[new] = held.pop(old)
            moved[column] = held
        # Not ``save``: a release refuses one, and nothing it serves changed.
        rows.filter(pk=row.pk).update(**moved)


def _hold_releases(connection):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"builder_release:{connection.schema_name}"],
        )


def rename(apps, schema_editor):
    def rows(app, model):
        return apps.get_model(app, model).objects.using(
            schema_editor.connection.alias
        )

    _hold_releases(schema_editor.connection)
    for name in NAMES:
        old, new = f"template:{name}", f"page:{name}"
        rows("builder", "BuilderDocument").filter(key=old).update(
            key=new, kind="page"
        )
        _rename_in(rows("builder", "BuilderRelease"), ["versions"], old, new)
        _rename_in(
            rows("builder", "BuilderScheduledPublish"),
            ["versions", "revisions"],
            old,
            new,
        )
        _rename_in(
            rows("builder", "BuilderPreviewLink"), ["snapshots"], old, new
        )
        rows("builder", "BuilderReference").filter(document=old).update(
            document=new
        )
        rows("forms", "FormAnswer").filter(document_key=old).update(
            document_key=new
        )


class Migration(migrations.Migration):
    dependencies = [
        ("builder", "0020_release_page_text_catalogue"),
        ("forms", "0003_answers_notice"),
    ]

    operations = [migrations.RunPython(rename, migrations.RunPython.noop)]
