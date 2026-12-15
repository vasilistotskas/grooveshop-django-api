"""Startup guard: a Google Ads event log row outlives every replay of its
send (``core.order_event_log.retention_errors``)."""

from __future__ import annotations

from django.conf import settings
from django.core.checks import register

from core.order_event_log import retention_errors

RETENTION_BELOW_REPLAY_WINDOW = "google_ads_dm.E001"


@register()
def event_log_outlives_the_replay_window(app_configs, **kwargs):
    return retention_errors(
        name="GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS",
        days=settings.GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS,
        error_id=RETENTION_BELOW_REPLAY_WINDOW,
    )
