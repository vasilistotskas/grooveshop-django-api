"""Shared final-failure recording for per-order event logs
(``src/core/order_event_log.py``).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import connection

from core.order_event_log import (
    MARK_FAILED_MAX_RETRIES,
    MARK_FAILED_RETRY_BACKOFF_MAX_SECONDS,
    MARK_FAILED_RETRY_BACKOFF_SECONDS,
    mark_order_event_log_failed,
)
from core.retry import TRANSIENT_DB_ERRORS
from ga4_mp.models import Ga4MpEventLog, Ga4MpEventStatus, Ga4MpSkipReason
from tests.unit.ga4_mp.conftest import ga4_order
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)

pytestmark = pytest.mark.django_db


def test_mark_failed_retry_policy_retries_transient_db_errors():
    assert mark_order_event_log_failed.autoretry_for == TRANSIENT_DB_ERRORS
    assert mark_order_event_log_failed.max_retries == MARK_FAILED_MAX_RETRIES
    assert (
        mark_order_event_log_failed.retry_backoff
        == MARK_FAILED_RETRY_BACKOFF_SECONDS
    )
    assert (
        mark_order_event_log_failed.retry_backoff_max
        == MARK_FAILED_RETRY_BACKOFF_MAX_SECONDS
    )
    assert mark_order_event_log_failed.retry_jitter is True


def test_pending_row_becomes_failed_with_message():
    order = ga4_order()
    row = Ga4MpEventLog.objects.create(
        order=order, status=Ga4MpEventStatus.PENDING
    )

    updated = mark_order_event_log_failed.run(
        "ga4_mp.Ga4MpEventLog", order.pk, "db connection lost"
    )

    assert updated == 1
    row.refresh_from_db()
    assert row.status == Ga4MpEventStatus.FAILED
    assert row.error_message == "db connection lost"


@pytest.mark.parametrize(
    ("status", "extra"),
    [
        (Ga4MpEventStatus.SENT, {"http_status": 204}),
        (
            Ga4MpEventStatus.SKIPPED,
            {"skip_reason": Ga4MpSkipReason.NO_CONTEXT},
        ),
        (Ga4MpEventStatus.FAILED, {"error_message": "original error"}),
    ],
    ids=["sent", "skipped", "already failed"],
)
def test_non_pending_rows_are_left_unchanged(status, extra):
    order = ga4_order()
    row = Ga4MpEventLog.objects.create(order=order, status=status, **extra)
    expected_message = row.error_message

    updated = mark_order_event_log_failed.run(
        "ga4_mp.Ga4MpEventLog", order.pk, "later failure"
    )

    assert updated == 0
    row.refresh_from_db()
    assert row.status == status
    assert row.error_message == expected_message


def test_runs_in_the_schema_it_was_queued_from():
    store = store_tenant("order_event_log_store")
    order = ga4_order()
    row = Ga4MpEventLog.objects.create(
        order=order, status=Ga4MpEventStatus.PENDING
    )
    observed: list[tuple[str, int | None]] = []
    real_get_model = apps.get_model

    def spy_get_model(*args, **kwargs):
        observed.append(
            (connection.schema_name, getattr(connection.tenant, "pk", None))
        )
        return real_get_model(*args, **kwargs)

    previous = bind_store_tenant(store)
    try:
        with patch(
            "core.order_event_log.apps.get_model", side_effect=spy_get_model
        ):
            updated = mark_order_event_log_failed.apply_async(
                kwargs={
                    "model_label": "ga4_mp.Ga4MpEventLog",
                    "order_id": order.pk,
                    "error_message": "db outage",
                }
            ).get()
    finally:
        unbind_store_tenant(previous)

    assert updated == 1
    assert observed == [(store.schema_name, store.pk)]
    row.refresh_from_db()
    assert row.status == Ga4MpEventStatus.FAILED
    assert row.error_message == "db outage"
