"""Look up every YouTube video the stores' texts embed, now.

What the schedule does every day (``refresh-youtube-videos``), for a release
or a restored database that cannot wait for it. ``--dry-run`` asks YouTube
nothing and writes nothing: it reads the texts and says how many videos they
embed and how many of those are known.
"""

from __future__ import annotations

from collections import Counter

from django import db
from django.core.management.base import BaseCommand, CommandError

from core.management.tenant_mixin import TenantCommandMixin
from videos import texts, youtube


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Ask YouTube about every video the store's texts embed: whether it is "
        "Made For Kids, and its details."
    )
    require_tenant_scope = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only count what the texts embed and what is known of it.",
        )

    def handle(self, *args, **options):
        failures: list[str] = []
        for context in self.iter_tenant_contexts(options):
            with context:
                try:
                    if not options["dry_run"]:
                        youtube.refresh_all()
                except Exception as error:
                    # The other stores are still looked up: the run fails at
                    # its end, naming each store that failed.
                    failures.append(f"{db.connection.schema_name}: {error}")
                self._report()
        if failures:
            raise CommandError("Not refreshed: " + "; ".join(failures))

    def _report(self) -> None:
        embedded = texts.embedded_videos()
        known = youtube.made_for_kids()
        by_status = Counter(known.get(video_id) for video_id in embedded)
        self.stdout.write(
            f"Embedded: {len(embedded)}. Made For Kids: {by_status[True]}, "
            f"not: {by_status[False]}, not known: {by_status[None]}."
        )
        by_model = Counter(
            model._meta.label
            for owners in embedded.values()
            for model in owners
        )
        for label, count in sorted(by_model.items()):
            self.stdout.write(f"  {label}: {count}")
