"""Deployment environment mapping for the ``releases`` app."""

from __future__ import annotations

from django.conf import settings

from releases.enum import Environment


def expected_sync_environment() -> Environment | None:
    """The environment this server enforces on ``PUT /api/v1/internal/releases/sync``.

    ``production`` and ``staging`` accept only their own environment; ``dev``
    and ``ci`` return ``None`` so any valid ``Environment`` enum value in the
    sync body is accepted.
    """
    env = (getattr(settings, "SYSTEM_ENV", "") or "").lower()
    if env == Environment.PRODUCTION:
        return Environment.PRODUCTION
    if env == Environment.STAGING:
        return Environment.STAGING
    return None


def active_environment() -> Environment:
    """The environment whose entries this server displays."""
    if expected_sync_environment() is Environment.STAGING:
        return Environment.STAGING
    return Environment.PRODUCTION
