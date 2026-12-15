"""A sender's ``SENT`` row is what stops a second send, and a publish the broker
refused is replayed for ``DEFERRED_DISPATCH_RETENTION_DAYS``
(``tenant.tasks.redispatch_deferred_tasks``): a shorter log retention is a
system check error (``core.order_event_log.retention_errors``)."""

from __future__ import annotations

import pytest
from django.core.checks import run_checks

LOGS = [
    ("GA4_MP_EVENT_LOG_RETENTION_DAYS", "ga4_mp.E001"),
    ("GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS", "google_ads_dm.E001"),
]


@pytest.mark.django_db
@pytest.mark.parametrize(("setting", "error_id"), LOGS)
@pytest.mark.parametrize(
    ("days", "refused"),
    [(6, True), (7, False), (8, False)],
    ids=["shorter than the window", "the window", "longer"],
)
def test_a_log_retention_below_the_replay_window_is_an_error(
    settings, setting, error_id, days, refused
):
    settings.DEFERRED_DISPATCH_RETENTION_DAYS = 7
    setattr(settings, setting, days)

    found = [error.id for error in run_checks() if error.id == error_id]

    assert found == ([error_id] if refused else [])
