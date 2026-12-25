"""Managers and querysets for the ``releases`` app."""

from __future__ import annotations

from typing import Self

from core.managers.base import (
    OptimizedManager,
    OptimizedQuerySet,
    TranslatableOptimizedManager,
    TranslatableOptimizedQuerySet,
)


class ReleaseQuerySet(OptimizedQuerySet):
    pass


class ReleaseManager(OptimizedManager):
    queryset_class = ReleaseQuerySet


class WhatsNewEntryQuerySet(TranslatableOptimizedQuerySet):
    def live(self) -> Self:
        """Entries that have not been withdrawn."""
        return self.filter(withdrawn_at__isnull=True)

    def for_list(self) -> Self:
        return self.with_translations().select_related("release")


class WhatsNewEntryManager(TranslatableOptimizedManager):
    queryset_class = WhatsNewEntryQuerySet

    def get_queryset(self) -> WhatsNewEntryQuerySet:
        return WhatsNewEntryQuerySet(self.model, using=self._db)

    def for_list(self) -> WhatsNewEntryQuerySet:
        return self.get_queryset().for_list()
