"""List the profile photos no account shows, and with ``--delete`` remove
them.

Erasures and photo replacements made before each was recorded left their
files behind (``user.services.photo_removal``). Without ``--delete`` it
reads only.
"""

from __future__ import annotations

from django import db
from django.core.management.base import BaseCommand, CommandError

from core.cache.edge import EdgePurgeError
from core.management.tenant_mixin import TenantCommandMixin
from user import tasks
from user.services import photo_removal


class Command(TenantCommandMixin, BaseCommand):
    help = "List (or --delete) the profile photos no account shows."
    require_tenant_scope = True
    # Erasure is owed by every store.
    include_suspended_stores = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)
        parser.add_argument(
            "--delete",
            action="store_true",
            help="Remove the listed files and their cached copies.",
        )

    def handle(self, *args, **options):
        failed = []
        for context in self.iter_tenant_contexts(options):
            with context:
                try:
                    if not self._run(delete=options["delete"]):
                        failed.append(db.connection.schema_name)
                except (OSError, db.DatabaseError, EdgePurgeError) as exc:
                    failed.append(db.connection.schema_name)
                    self.stderr.write(self.style.ERROR(str(exc)))
        if failed:
            raise CommandError(f"Not finished: {', '.join(failed)}")

    def _run(self, *, delete: bool) -> bool:
        """Whether every file of the active schema was dealt with."""
        names = photo_removal.orphaned_photos()
        for name in names:
            self.stdout.write(f"    {name}")
        self.stdout.write(f"    {len(names)} photo(s) no account shows")
        if not delete:
            return True
        for name in names:
            photo_removal.record_photo_removal(name)
        counts = tasks.remove_recorded_photos()
        self.stdout.write(f"    {counts['removed']} removed")
        if counts["waiting"]:
            self.stdout.write(
                f"    {counts['waiting']} file(s) gone; a task purges their "
                f"images from Cloudflare in {photo_removal.PURGE_DELAY}"
            )
        return not counts["kept"]
