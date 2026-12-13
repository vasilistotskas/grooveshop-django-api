"""The agent app's choices: an AI-app action's tier and the state of the
change it made or proposed (``docs/agent-actions.md``)."""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _


class Tier(models.TextChoices):
    """How far an action's effect reaches, which decides how it runs.

    Fixed per action: the agent gateway derives the MCP tool's
    annotations from it.
    """

    A = "a", _("Draft: changes nothing customers see")
    B = "b", _("Live: changes what customers see")
    C = "c", _("Outward: reaches people outside the store")

    @property
    def rank(self) -> int:
        """Its place from A (0) up: a scope's ceiling is compared on it."""
        return list(Tier).index(self)


class ChangeState(models.TextChoices):
    """Where an AI app's change stands. A tier A change is recorded
    ``applied``; a tier B or C one starts ``proposed`` and a person decides
    it before it expires."""

    PROPOSED = "proposed", _("Proposed")
    APPLIED = "applied", _("Applied")
    DECLINED = "declined", _("Declined")
    EXPIRED = "expired", _("Expired")


class PostState(models.TextChoices):
    """Where a blog post stands for shoppers (``agent.actions.blog``)."""

    DRAFT = "draft", _("Draft")
    SCHEDULED = "scheduled", _("Scheduled")
    PUBLISHED = "published", _("Published")
