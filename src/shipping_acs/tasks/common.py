"""Shared guard for the ACS tasks: skip a tenant with no ACS credentials."""

from __future__ import annotations

import logging

from django import db

from shipping_acs import config as acs_config

logger = logging.getLogger(__name__)


def skip_if_acs_unconfigured(task_name: str) -> bool:
    """Return True (and log) when ACS has no credentials for this tenant.

    Fanout tasks (``run_for_all_tenants``) dispatch to every active
    tenant regardless of which carriers they've actually configured —
    an unconfigured tenant must be skipped cleanly here rather than
    letting ``AcsClient.__init__`` blow up with ``AcsConfigError``
    partway through the task.
    """

    if acs_config.is_configured():
        return False
    logger.info(
        "%s: ACS not configured for tenant=%s — skipping",
        task_name,
        getattr(db.connection, "schema_name", "public"),
    )
    return True
