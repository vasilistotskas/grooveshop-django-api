"""The steps a deploy runs around the rollout, in one Django process.

``ReleaseStepsCommand`` runs the commands of its ``steps`` in order, each as
``manage.py`` would run it on its own:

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
from typing import Any, ClassVar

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


def _start_as_a_new_process_would() -> None:
    """Drop what a step left on the connections: sessions (with their
    settings and locks), the active schema and the active language."""
    for alias in db.connections:
        db.connections[alias].close()
        # A pooled session outlives close(): the pool goes with it.
        db.connections[alias].close_pool()
    db.connection.set_schema_to_public()
    translation.deactivate()


class ReleaseStepsCommand(BaseCommand):
    """Runs ``steps``; each line of its own output starts with ``label``, and
    ``stopped`` says what it means that a gate failed."""

    label: ClassVar[str]
    stopped: ClassVar[str]
    steps: ClassVar[tuple[Step, ...]]

    def handle(self, *args: Any, **options: Any) -> None:
        last = len(self.steps) - 1
        for number, step in enumerate(self.steps):
            label = f"[{self.label}] step {number}/{last}"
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
                        f"\n{label} FAILED: {step.command}. {self.stopped}"
                    )
                    raise
                self._report(label, step, error)
        self.stdout.write(f"[{self.label}] all steps complete")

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
