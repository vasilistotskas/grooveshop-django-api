"""The sites that an import leaves alone while it fetches pictures.

One that asks for fewer requests, or that does not answer several times in a
row, gets a pause, longer each time, and its pictures come after it. Any
answer ends the count. One that never answers again is given up on, and only a
person who asks for the missing pictures has it asked once more.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any

from django.utils import timezone

from core.net.safe_fetch import (
    FetchBusyError,
    FetchTemporaryError,
    FetchTimeoutError,
)
from product.models.catalogue_import import CatalogueImport

#: How often in a row a site may not answer before it gets a pause.
FAILURES = 5
#: The pauses, each shorter than the time after which an import that did not
#: move counts as lost (``imports.STALLED_AFTER``).
PAUSES = tuple(timedelta(minutes=minutes) for minutes in (1, 2, 4, 4))


class Sites:
    """What an import knows of the sites it fetches from, kept on it."""

    def __init__(self, this: CatalogueImport) -> None:
        self._this = this
        #: Site to {"failed": in a row, "pauses": so far, "until": the end of
        #: the one it has}; one that answers is not here.
        self._known: dict[str, dict[str, Any]] = this.sites

    def heard(self, site: str, error: BaseException | None) -> None:
        """Note how *site* answered: with *error*, or with a file."""
        if not isinstance(error, FetchTemporaryError | FetchTimeoutError):
            self._known.pop(site, None)
            return
        known = self._known.setdefault(
            site, {"failed": 0, "pauses": 0, "until": ""}
        )
        if self._rests(known):
            # Asked together with the one that brought the pause.
            return
        known["failed"] += 1
        if isinstance(error, FetchBusyError) or known["failed"] >= FAILURES:
            known["failed"] = 0
            pause = PAUSES[min(known["pauses"], len(PAUSES) - 1)]
            known["until"] = (timezone.now() + pause).isoformat()
            known["pauses"] += 1

    def save(self) -> None:
        CatalogueImport.objects.filter(pk=self._this.pk).update(
            sites=self._known
        )

    @staticmethod
    def _rests(known: dict[str, Any]) -> bool:
        until = known["until"]
        return bool(until) and datetime.fromisoformat(until) > timezone.now()

    @property
    def given_up(self) -> list[str]:
        """Those that had every pause and still do not answer."""
        return [
            site
            for site, known in self._known.items()
            if known["pauses"] > len(PAUSES)
        ]

    @property
    def resting(self) -> list[str]:
        return [
            site for site, known in self._known.items() if self._rests(known)
        ]

    def rested_after(self, sites: Collection[str]) -> timedelta:
        """How long until the first of *sites* has had its pause."""
        ends = [
            datetime.fromisoformat(self._known[site]["until"]) for site in sites
        ]
        return min(ends) - timezone.now()
