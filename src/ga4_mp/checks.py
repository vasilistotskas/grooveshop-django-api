"""Startup guard: a GA4 event log row outlives every replay of its
send (``core.order_event_log.retention_errors``)."""

from __future__ import annotations

from django.conf import settings
from django.core.checks import register

from core.order_event_log import retention_errors

RETENTION_BELOW_REPLAY_WINDOW = "ga4_mp.E001"


@register()
def event_log_outlives_the_replay_window(app_configs, **kwargs):
    return retention_errors(
        name="GA4_MP_EVENT_LOG_RETENTION_DAYS",
        days=settings.GA4_MP_EVENT_LOG_RETENTION_DAYS,
        error_id=RETENTION_BELOW_REPLAY_WINDOW,
    )
