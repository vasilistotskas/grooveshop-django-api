"""Stale ``PENDING`` sweep for ``GoogleAdsDmEventLog``
(``src/google_ads_dm/tasks.py``).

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
from google_ads_dm.models import GoogleAdsDmEventLog
from google_ads_dm.tasks import (
    STALE_PENDING_ERROR_MESSAGE,
    dispatch_purchase_event,
    fail_stale_pending_google_ads_dm_events,
)
from tests.unit.google_ads_dm.conftest import ads_order

pytestmark = pytest.mark.django_db


def _retry_window() -> timedelta:
    return stale_pending_age(
        dispatch_purchase_event,
        timeout_seconds=settings.GOOGLE_ADS_DM_TIMEOUT_SECONDS,
    )


def test_old_pending_row_becomes_failed():
    order = ads_order()
    row = GoogleAdsDmEventLog.objects.create(
        order=order, status=EventStatus.PENDING
    )
    stale_time = timezone.now() - _retry_window() - timedelta(minutes=1)
    GoogleAdsDmEventLog.objects.filter(pk=row.pk).update(updated_at=stale_time)

    result = fail_stale_pending_google_ads_dm_events.run()

    assert result == {"failed": 1}
    row.refresh_from_db()
    assert row.status == EventStatus.FAILED
    assert row.error_message == STALE_PENDING_ERROR_MESSAGE


def test_recent_pending_and_sent_rows_stay_unchanged():
    recent_order = ads_order()
    recent = GoogleAdsDmEventLog.objects.create(
        order=recent_order, status=EventStatus.PENDING
    )
    sent_order = ads_order()
    sent = GoogleAdsDmEventLog.objects.create(
        order=sent_order, status=EventStatus.SENT, http_status=200
    )
    stale_time = timezone.now() - _retry_window() - timedelta(hours=1)
    GoogleAdsDmEventLog.objects.filter(pk=sent.pk).update(updated_at=stale_time)

    result = fail_stale_pending_google_ads_dm_events.run()

    assert result == {"failed": 0}
    recent.refresh_from_db()
    sent.refresh_from_db()
    assert recent.status == EventStatus.PENDING
    assert recent.error_message == ""
    assert sent.status == EventStatus.SENT
    assert sent.error_message == ""
