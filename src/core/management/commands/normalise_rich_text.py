"""Bring stored rich text up to what a save writes today.

``RichTextField`` stores ``stored_rich_text`` on every save (the policy
of ``core.utils.sanitize``, no empty headings, every uploaded image's
real size); this command brings the rows saved before each step existed
up to date. Safe to run again: a row already in that form is left alone.

A row holding content the policy would drop (``lost_content``: an embed
from a host that is not allowed, say) is the one a save refuses. It is
left as it is and counted as skipped, never stripped: someone has to
decide what replaces that content.

It writes the column directly rather than saving the row. A save
re-validates the whole body and would refuse one the policy has since
tightened over, and it re-indexes and records history for a change that
touches no text. The search index holds a rich-text field's visible text
only (``core.utils.html_text``), so neither step can change a document
and nothing needs reindexing after this run. The storefront keeps serving
a cached page until it expires, so run ``purge_edge_cache`` afterwards to
have the change served at once.

Fields come from the app registry, so a model that gains a rich-text
column is covered without touching this command.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.core.management.base import BaseCommand
from django.db import models

from core.fields.rich_text import RichTextField, stored_rich_text
from core.management.commands.media_reference_audit import tenant_models
from core.management.tenant_mixin import TenantCommandMixin
from core.utils.sanitize import lost_content


@dataclass
class Tally:
    scanned: int = 0
    changed: int = 0
    skipped: int = 0


def rich_text_fields() -> list[tuple[type[models.Model], list]]:
    """Every concrete TENANT_APPS model with a ``RichTextField``."""
    pairs = []
    for model in tenant_models():
        fields = [
            f for f in model._meta.get_fields() if isinstance(f, RichTextField)
        ]
        if fields:
            pairs.append((model, fields))
    return pairs


def normalise_current_schema(
    pairs, *, dry_run: bool = False
) -> dict[str, Tally]:
    """Update every rich-text column in the connected schema.

    ``_base_manager`` rather than the default manager: a soft-deleted
    row is hidden by the default one and can still be restored.
    """
    tallies: dict[str, Tally] = {}
    for model, fields in pairs:
        for field in fields:
            tally = tallies.setdefault(
                f"{model._meta.label}.{field.name}", Tally()
            )
            rows = model._base_manager.order_by().values_list(
                model._meta.pk.name, field.name
            )
            for pk, body in rows.iterator(chunk_size=200):
                tally.scanned += 1
                if not body:
                    continue
                if lost_content(body):
                    tally.skipped += 1
                    continue
                updated = stored_rich_text(body)
                if updated == body:
                    continue
                if dry_run:
                    tally.changed += 1
                    continue
                # Only over the text it was made from: a save that landed
                # since stored its own in this form already.
                tally.changed += model._base_manager.filter(
                    **{model._meta.pk.name: pk, field.name: body}
                ).update(**{field.name: updated})
    return tallies


class Command(TenantCommandMixin, BaseCommand):
    help = "Bring stored rich text up to what a save writes today."
    require_tenant_scope = True
    include_suspended_stores = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would change and write nothing.",
        )

    def handle(self, *args, **options):
        pairs = rich_text_fields()
        total = 0
        skipped = 0
        for context in self.iter_tenant_contexts(options):
            with context:
                tallies = normalise_current_schema(
                    pairs, dry_run=options["dry_run"]
                )
            for label, tally in tallies.items():
                total += tally.changed
                skipped += tally.skipped
                if tally.scanned:
                    self.stdout.write(
                        f"    {label}: {tally.changed} of "
                        f"{tally.scanned} row(s) changed, "
                        f"{tally.skipped} skipped"
                    )
        verb = "would change" if options["dry_run"] else "changed"
        self.stdout.write(self.style.SUCCESS(f"{verb} {total} row(s)."))
        if skipped:
            self.stdout.write(
                self.style.WARNING(
                    f"skipped {skipped} row(s) holding content a save "
                    "refuses; edit them in the admin."
                )
            )
