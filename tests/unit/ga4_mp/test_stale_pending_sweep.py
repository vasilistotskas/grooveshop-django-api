"""Stale ``PENDING`` sweep for ``Ga4MpEventLog`` (``src/ga4_mp/tasks.py``).

A final automatic retry that fails on a database error before ``_send_once``
writes leaves the row ``PENDING`` with no retry left. The hourly sweep
marks rows not updated for longer than the retry window ``FAILED`` while
leaving recent ``PENDING`` rows and ``SENT`` rows alone.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.conf import settings
from django.utils import timezone

from core.order_event_log import EventStatus, stale_pending_age
from ga4_mp.models import Ga4MpEventLog
from ga4_mp.tasks import (
    STALE_PENDING_ERROR_MESSAGE,
    dispatch_purchase_event,
    fail_stale_pending_ga4_mp_events,
)
from tests.unit.ga4_mp.conftest import ga4_order

pytestmark = pytest.mark.django_db


def _retry_window() -> timedelta:
    return stale_pending_age(
        dispatch_purchase_event,
        timeout_seconds=settings.GA4_MP_TIMEOUT_SECONDS,
    )


def test_old_pending_row_becomes_failed():
    order = ga4_order()
    row = Ga4MpEventLog.objects.create(order=order, status=EventStatus.PENDING)
    stale_time = timezone.now() - _retry_window() - timedelta(minutes=1)
    Ga4MpEventLog.objects.filter(pk=row.pk).update(updated_at=stale_time)

    result = fail_stale_pending_ga4_mp_events.run()

    assert result == {"failed": 1}
    row.refresh_from_db()
    assert row.status == EventStatus.FAILED
    assert row.error_message == STALE_PENDING_ERROR_MESSAGE


def test_recent_pending_and_sent_rows_stay_unchanged():
    recent_order = ga4_order()
    recent = Ga4MpEventLog.objects.create(
        order=recent_order, status=EventStatus.PENDING
    )
    sent_order = ga4_order()
    sent = Ga4MpEventLog.objects.create(
        order=sent_order, status=EventStatus.SENT, http_status=204
    )
    stale_time = timezone.now() - _retry_window() - timedelta(hours=1)
    Ga4MpEventLog.objects.filter(pk=sent.pk).update(updated_at=stale_time)

    result = fail_stale_pending_ga4_mp_events.run()

    assert result == {"failed": 0}
    recent.refresh_from_db()
    sent.refresh_from_db()
    assert recent.status == EventStatus.PENDING
    assert recent.error_message == ""
    assert sent.status == EventStatus.SENT
    assert sent.error_message == ""
