"""Prepare a release before its pods roll, in one Django process.

The Argo CD PreSync hook of grooveshop-infrastructure prepares a release
once per deploy, on the new image, while the release before still serves.
This is the one command its job runs. It runs the commands of ``STEPS`` in
order, each as ``manage.py`` would run it on its own:

- a **gate** that fails stops the run with that command's own error and
  exit status, so nothing after it happens and the deploy stops;
- any other step **reports** its failure and the run goes on: it brings
  something up to date that the release serves without.

A step that finds no store has nothing to do, whichever it is: a fresh
bring-up deploys before its first one is made.

Between steps the database sessions are closed and the connection goes
back to the public schema, so no step inherits another's session settings,
locks, broken connection or active schema. ``docs/migrations.md``.
"""

from __future__ import annotations

import traceback
from dataclasses import dataclass, field
from typing import Any

from django import db
from django.core import management
from django.core.management.base import BaseCommand, CommandError
from django.utils import translation

from core.management.tenant_mixin import NO_ACTIVE_TENANTS_RETURNCODE


@dataclass(frozen=True)
class Step:
    command: str
    purpose: str
    options: dict[str, Any] = field(default_factory=dict)
    gate: bool = True
    # What a step that only reports tells the operator when it fails.
    advice: str = ""


STEPS = (
    Step("migration_preflight", "deploy safety"),
    Step("migrate_schemas", "tenant-aware"),
    Step("check_store_settings", "stored settings pass their validators"),
    Step("collectstatic", "static files", {"interactive": False}),
    Step(
        "meilisearch_apply_settings",
        "index settings",
        {"all_tenants": True},
        gate=False,
        advice=(
            "Index settings are DRIFTED for the stores named above, and "
            "search will misbehave (sort and filter queries can fail) until "
            "they are applied: once Meilisearch is reachable, run "
            "manage.py meilisearch_apply_settings --all-tenants"
        ),
    ),
    Step(
        "backfill_recommendation_slots",
        "missing recommendation slots",
        gate=False,
        advice="Run manage.py backfill_recommendation_slots again",
    ),
    Step(
        "backfill_offered_prices",
        "offers from before their record",
        {"all_tenants": True},
    ),
    Step("mark_migrations_may_serve", "this release may serve from here on"),
)


def _start_as_a_new_process_would() -> None:
    """Drop what a step left on the connections: sessions (with their
    settings and locks), the active schema and the active language."""
    for alias in db.connections:
        db.connections[alias].close()
        # A pooled session outlives close(): the pool goes with it.
        db.connections[alias].close_pool()
    db.connection.set_schema_to_public()
    translation.deactivate()


class Command(BaseCommand):
    help = (
        "Run every step that prepares a release before its pods roll: "
        "migration preflight, migrations, settings check, static files, "
        "search settings, recommendation slots, record of offers, serving "
        "marker."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        last = len(STEPS) - 1
        for number, step in enumerate(STEPS):
            label = f"[prepare] step {number}/{last}"
            _start_as_a_new_process_would()
            self.stdout.write(f"{label}: {step.command} ({step.purpose})")
            try:
                management.call_command(step.command, **step.options)
            except (Exception, SystemExit) as error:
                # A step that exits would end the run, and with status 0 the
                # deploy would go on without the steps after it.
                if isinstance(error, SystemExit) and error.code in {None, 0}:
                    continue
                if (
                    isinstance(error, CommandError)
                    and error.returncode == NO_ACTIVE_TENANTS_RETURNCODE
                ):
                    self.stdout.write(
                        f"{label}: no active tenants yet - nothing to converge"
                    )
                    continue
                if step.gate:
                    # A new line first: a step can fail with one unfinished.
                    self.stderr.write(
                        f"\n{label} FAILED: {step.command}. The deploy stops."
                    )
                    raise
                self._report(label, step, error)
        self.stdout.write("[prepare] all steps complete")

    def _report(self, label: str, step: Step, error: BaseException) -> None:
        """Say why a step that stops nothing did not finish."""
        # Printed, not logged: the log alerts page on logged errors, and
        # this one is the operator's to act on from the deploy's log.
        if isinstance(error, CommandError):
            self.stderr.write(f"CommandError: {error}")
        else:
            self.stderr.write("".join(traceback.format_exception(error)))
        self.stderr.write(
            f"{label} FAILED: {step.command}. The deploy CONTINUES. "
            f"{step.advice}"
        )
