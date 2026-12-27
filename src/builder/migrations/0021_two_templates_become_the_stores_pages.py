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


def rename(apps, schema_editor):
    def rows(app, model):
        return apps.get_model(app, model).objects.using(
            schema_editor.connection.alias
        )

    documents = rows("builder", "BuilderDocument")
    for name in NAMES:
        old, new = f"template:{name}", f"page:{name}"
        # A page of the store under that name is the one it serves already.
        if documents.filter(key=new).exists():
            continue
        documents.filter(key=old).update(key=new, kind="page")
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
