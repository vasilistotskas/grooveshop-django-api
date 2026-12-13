"""Choices for release metadata and What's New entries."""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from tenant.features import STORE_FEATURES


class Environment(models.TextChoices):
    """Deployment environment a release or What's New entry is live in."""

    PRODUCTION = "production", _("Production")
    STAGING = "staging", _("Staging")


class Service(models.TextChoices):
    """Service names reported by the deployment recorder."""

    BACKEND = "backend", _("Backend")
    FRONTEND_NUXT = "frontend-nuxt", _("Storefront")
    AGENT_GATEWAY = "agent-gateway", _("Agent Gateway")
    MEDIA_STREAM = "media-stream", _("Media Stream")
    DOCS = "docs", _("Documentation")


class Kind(models.TextChoices):
    """Reader-facing change kind for a What's New entry."""

    NEW = "new", _("New")
    IMPROVED = "improved", _("Improved")
    FIXED = "fixed", _("Fixed")
    REMOVED = "removed", _("Removed")


class Area(models.TextChoices):
    """Store admin sidebar section (or platform) an entry belongs to.

    Labels match the existing sidebar section strings in
    ``src/admin/navigation.py`` so no duplicate msgids are introduced.
    """

    SALES = "sales", _("Sales")
    CATALOG = "catalog", _("Catalog")
    CUSTOMERS = "customers", _("Customers")
    MARKETING = "marketing", _("Marketing")
    CONTENT = "content", _("Content")
    SHIPPING = "shipping", _("Shipping")
    SETTINGS = "settings", _("Settings")
    PLATFORM = "platform", _("Platform")


class Audience(models.TextChoices):
    """Lowest role that can use the change; ``platform`` is control plane only."""

    STAFF = "staff", _("Staff")
    ADMIN = "admin", _("Admin")
    OWNER = "owner", _("Owner")
    PLATFORM = "platform", _("Platform")


#: Choices for ``WhatsNewEntry.feature``, derived from ``STORE_FEATURES``.
STORE_FEATURE_CHOICES: list[tuple[str, str]] = [
    (key, key) for key in STORE_FEATURES
]
