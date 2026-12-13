"""Generate ``whats-new/entry.schema.json`` from the live enums and settings."""

from __future__ import annotations

from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from releases.schema import render_entry_schema

SCHEMA_RELATIVE_PATH = Path("whats-new") / "entry.schema.json"


class Command(BaseCommand):
    help = (
        "Write the JSON Schema for What's New entry files to "
        "whats-new/entry.schema.json."
    )

    def handle(self, *args, **options) -> None:
        target = Path(settings.BASE_DIR) / SCHEMA_RELATIVE_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_entry_schema(), encoding="utf-8")
        self.stdout.write(f"Wrote {SCHEMA_RELATIVE_PATH.as_posix()}")
