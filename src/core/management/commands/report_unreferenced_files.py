"""Count the uploaded files that no row of the database names.

What the weekly sweep (``core.unreferenced_files``) would come to remove,
folder by folder, without the grace period. Read-only: it deletes nothing and
starts no grace period. Run it before switching a store's
``UNREFERENCED_FILES_DELETE_ENABLED`` on, and look at the names:

    uv run python manage.py report_unreferenced_files --all-tenants
    uv run python manage.py report_unreferenced_files --tenant webside --names
"""

from __future__ import annotations

from collections import Counter

from django import db
from django.core.management.base import BaseCommand, CommandError

from core.management.tenant_mixin import TenantCommandMixin
from core.unreferenced_files import StoredFile, SweepRefused, survey


def _mebibytes(files: list[StoredFile]) -> str:
    return f"{sum(file.size for file in files) / (1024 * 1024):.1f} MiB"


class Command(TenantCommandMixin, BaseCommand):
    help = "Count the uploaded files nothing in the store uses any more."
    require_tenant_scope = True
    include_suspended_stores = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)
        parser.add_argument(
            "--names",
            action="store_true",
            help="Also print each unreferenced file.",
        )

    def handle(self, *args, **options):
        failed = []
        for context in self.iter_tenant_contexts(options):
            with context:
                try:
                    self._report(names=options["names"])
                except (SweepRefused, db.DatabaseError, OSError) as exc:
                    failed.append(db.connection.schema_name)
                    self.stderr.write(self.style.ERROR(str(exc)))
        if failed:
            raise CommandError(f"Not read: {', '.join(failed)}")

    def _report(self, *, names: bool) -> None:
        found = survey(in_every_store=True)
        stored = Counter(file.folder for file in found.files)
        for folder, total in sorted(stored.items()):
            unused = [f for f in found.unreferenced if f.folder == folder]
            self.stdout.write(
                f"    {folder}: {len(unused)} of {total} file(s) "
                f"unreferenced, {_mebibytes(unused)}"
            )
            if names:
                for file in sorted(unused, key=lambda f: f.name):
                    self.stdout.write(f"        {file.name}")
        self.stdout.write(
            f"    total: {len(found.unreferenced)} of {len(found.files)} "
            f"file(s) unreferenced, {_mebibytes(found.unreferenced)}; "
            f"{len(found.unsearchable)} kept because their names cannot be "
            "looked for"
        )
