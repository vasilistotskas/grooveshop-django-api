"""The sweep that decides unpaid online orders, as production runs it."""

from __future__ import annotations

from order.payments.payment_hold import SWEEP_ENTRY
from scheduler.models import PeriodicTask


def sweep_runs() -> None:
    """Beat's row of the sweep. Without one no answer is ever due for an
    unpaid order (``payment_hold.answer_overdue``), so its cart's next
    checkout neither resumes nor replaces it."""
    PeriodicTask.objects.get_or_create(name=SWEEP_ENTRY)
