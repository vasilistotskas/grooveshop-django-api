"""Stale ``PENDING`` sweep for ``Ga4MpEventLog`` (``src/ga4_mp/tasks.py``).

A final automatic retry that fails on a database error before ``_send_once``
writes leaves the row ``PENDING`` with no retry left. The hourly sweep
marks rows not updated for longer than the retry window ``FAILED`` while
leaving recent ``PENDING`` rows and ``SENT`` rows alone.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from ga4_mp.models import Ga4MpEventLog, Ga4MpEventStatus
from ga4_mp.tasks import (
    STALE_PENDING_ERROR_MESSAGE,
    _stale_pending_age,
    fail_stale_pending_ga4_mp_events,
)
from tests.unit.ga4_mp.conftest import ga4_order

pytestmark = pytest.mark.django_db


def test_old_pending_row_becomes_failed():
    order = ga4_order()
    row = Ga4MpEventLog.objects.create(
        order=order, status=Ga4MpEventStatus.PENDING
    )
    stale_time = timezone.now() - _stale_pending_age() - timedelta(minutes=1)
    Ga4MpEventLog.objects.filter(pk=row.pk).update(updated_at=stale_time)

    result = fail_stale_pending_ga4_mp_events.run()

    assert result == {"failed": 1}
    row.refresh_from_db()
    assert row.status == Ga4MpEventStatus.FAILED
    assert row.error_message == STALE_PENDING_ERROR_MESSAGE


def test_recent_pending_and_sent_rows_stay_unchanged():
    recent_order = ga4_order()
    recent = Ga4MpEventLog.objects.create(
        order=recent_order, status=Ga4MpEventStatus.PENDING
    )
    sent_order = ga4_order()
    sent = Ga4MpEventLog.objects.create(
        order=sent_order, status=Ga4MpEventStatus.SENT, http_status=204
    )
    stale_time = timezone.now() - _stale_pending_age() - timedelta(hours=1)
    Ga4MpEventLog.objects.filter(pk=sent.pk).update(updated_at=stale_time)

    result = fail_stale_pending_ga4_mp_events.run()

    assert result == {"failed": 0}
    recent.refresh_from_db()
    sent.refresh_from_db()
    assert recent.status == Ga4MpEventStatus.PENDING
    assert recent.error_message == ""
    assert sent.status == Ga4MpEventStatus.SENT
    assert sent.error_message == ""
