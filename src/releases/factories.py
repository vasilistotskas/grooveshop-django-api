"""Factories for ``releases.Release`` and ``releases.WhatsNewEntry``."""

from __future__ import annotations

from typing import Any

import factory
from django.utils import timezone

from devtools.factories import CustomDjangoModelFactory, ModelFactory
from releases.enum import Area, Audience, Environment, Kind, Service
from releases.models import Release, WhatsNewEntry


class ReleaseFactory(ModelFactory[Release]):
    class Meta:
        model = Release

    environment = Environment.PRODUCTION
    service = Service.BACKEND
    tag = factory.Sequence(lambda n: f"v3.{n + 1}.0")
    notes = "Release notes"
    live_since = factory.LazyFunction(timezone.now)


class WhatsNewEntryFactory(CustomDjangoModelFactory[WhatsNewEntry]):
    class Meta:
        model = WhatsNewEntry

    environment = Environment.PRODUCTION
    entry_id = factory.Sequence(lambda n: f"backend/entry-{n + 1}")
    kind = Kind.NEW
    area = Area.SALES
    audience = Audience.STAFF
    feature = ""
    guide = ""
    release = factory.SubFactory(
        ReleaseFactory,
        environment=factory.SelfAttribute("..environment"),
    )
    published_at = factory.LazyFunction(timezone.now)
    withdrawn_at = None

    @classmethod
    def _get_translation_data(
        cls, context: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        return {
            "el": {
                "title": "Νέα λειτουργία",
                "body": "Περιγραφή της νέας λειτουργίας.",
            },
            "en": {
                "title": "New feature",
                "body": "Description of the new feature.",
            },
        }
