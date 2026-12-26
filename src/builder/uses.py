"""Which documents name a product or a category, for who is about to remove
one: those of the current release, those that wait for their time, and the
drafts nobody published yet.

``BuilderReference`` has the first. A version that waits recorded its own
references. A draft has none on record, so it is read here, by the store's
catalogue, as a save reads it (``builder.validation``).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterator
from functools import cached_property
from typing import Any

from django import db
from django.db.models import F
from django.utils.translation import gettext

from builder.errors import StorefrontUnavailableError
from builder.models import (
    BuilderDocument,
    BuilderReference,
    BuilderScheduledPublish,
    BuilderVersion,
    DocumentKind,
    ReferenceKind,
    ScheduleStatus,
    document_label,
)
from builder.services.publishing import lock_release_sequence
from builder.services.review import current_catalogue
from builder.stored import VERSIONED_TYPE, Kept
from builder.storefront import Catalogue
from builder.validation import (
    Walk,
    collect_data,
    collect_references,
)
from core.utils.ids import MAX_ID

#: The kinds whose uses are asked for here.
KINDS = (ReferenceKind.PRODUCT, ReferenceKind.CATEGORY)

#: (kind, id) of what a document names, the id as ``BuilderReference.target``.
type Named = frozenset[tuple[str, str]]


class DraftsUnread(ConnectionError):
    """The storefront did not say how to read the drafts: ask again later."""


def hold_documents() -> None:
    """Let no document change what it names until the transaction ends: no
    draft is saved, no page made and nothing published meanwhile. For who
    asks ``DocumentUses`` and removes what no document names. The locks are
    those of a publish, in its order."""
    lock_release_sequence()
    with db.connection.cursor() as cursor:
        table = db.connection.ops.quote_name(BuilderDocument._meta.db_table)
        cursor.execute(f"LOCK TABLE {table} IN SHARE MODE")


class DocumentUses:
    """The documents that name a record, asked for as often as needed: a
    draft is read again only once it was saved again."""

    def __init__(self) -> None:
        #: Document key to (revision, what it names).
        self._drafts: dict[str, tuple[int, Named]] = {}
        #: Version id to what it names: a version never changes.
        self._versions: dict[int, Named] = {}

    @cached_property
    def _catalogue(self) -> Catalogue:
        try:
            return current_catalogue()
        except StorefrontUnavailableError as error:
            raise DraftsUnread("the storefront's catalogue") from error

    def prepare(self) -> None:
        """Read the drafts there are now, so that ``of`` asks the storefront
        nothing while its caller holds a lock. Raises ``DraftsUnread``."""
        for _key, _named in self._unpublished():
            pass

    def of(self, kind: ReferenceKind, ids: Collection[int]) -> dict[int, str]:
        """Those of *ids*, of one of ``KINDS``, that a document names, and
        which documents, as a person reads it. Raises ``DraftsUnread``."""
        if not ids:
            return {}
        asked = {str(pk): pk for pk in ids}
        found: dict[int, dict[str, str]] = defaultdict(dict)
        # The current release last: a draft that is published meanwhile is
        # found there, or was found before.
        for text, documents in (
            (gettext("%(document)s (not published)"), self._unpublished()),
            (gettext("%(document)s (scheduled)"), self._scheduled()),
        ):
            for key, named in documents:
                for target, pk in asked.items():
                    if (kind, target) in named:
                        found[pk][key] = text % {
                            "document": document_label(key)
                        }
        for target, key in BuilderReference.objects.filter(
            kind=kind, target__in=asked
        ).values_list("target", "document"):
            found[asked[target]][key] = document_label(key)
        return {
            pk: ", ".join(label for _key, label in sorted(labels.items()))
            for pk, labels in found.items()
        }

    def _scheduled(self) -> Iterator[tuple[str, Named]]:
        waiting = [
            (key, pk)
            for versions in BuilderScheduledPublish.objects.filter(
                status=ScheduleStatus.PENDING
            ).values_list("versions", flat=True)
            for key, pk in versions.items()
        ]
        new = {pk for _key, pk in waiting} - self._versions.keys()
        if new:
            for pk, refs in BuilderVersion.objects.filter(
                pk__in=new
            ).values_list("pk", "refs"):
                self._versions[pk] = frozenset(
                    (kind, target)
                    for kind in KINDS
                    for target in refs.get(kind, ())
                )
        for key, pk in waiting:
            yield key, self._versions.get(pk, frozenset())

    def _unpublished(self) -> Iterator[tuple[str, Named]]:
        """The drafts that differ from the current release, or may."""
        for key, revision in list(
            BuilderDocument.objects.exclude(
                published_revision=F("draft_revision")
            ).values_list("key", "draft_revision")
        ):
            held = self._drafts.get(key)
            if held is None or held[0] != revision:
                saved = (
                    BuilderDocument.objects.filter(key=key)
                    .values_list("kind", "draft", "draft_revision")
                    .first()
                )
                if saved is None:
                    # Deleted since its key was read.
                    continue
                kind, draft, revision = saved
                held = self._drafts[key] = (
                    revision,
                    _named(DocumentKind(kind), key, draft, self._catalogue),
                )
            yield key, held[1]


def _named(
    kind: DocumentKind, key: str, data: dict[str, Any], catalogue: Catalogue
) -> Named:
    found: set[tuple[str, str]] = set()
    for definition, settings_ in _parts(kind, data, catalogue):
        walk = Walk(
            catalogue=catalogue,
            kind=kind,
            key=key,
            feature_on=lambda _name: True,
            kept=Kept(),
        )
        if definition is not None:
            collect_references(walk, definition, settings_, "")
            collect_data(walk, definition, settings_, "")
            found.update((of, target) for of, target, _where in walk.refs)
        if definition is None or walk.issues:
            # What the catalogue does not explain may name anything.
            found.update(
                (of, str(number))
                for number in _numbers(settings_)
                for of in KINDS
            )
    return frozenset(each for each in found if each[0] in KINDS)


def _parts(
    kind: DocumentKind, data: dict[str, Any], catalogue: Catalogue
) -> Iterator[tuple[Any, Any]]:
    """The settings of a document and of each block in it, at any depth, with
    their definition, or ``None`` for one this catalogue does not have."""
    if "settings" in data:
        yield catalogue.roots.get(kind.value), data["settings"]
    nodes = list(data.get("sections", {}).values())
    while nodes:
        node = nodes.pop()
        nodes.extend((node.get("blocks") or {}).values())
        match = VERSIONED_TYPE.match(node["type"])
        definition = catalogue.get(match[1]) if match else None
        if definition is not None and definition.versioned_type != node["type"]:
            definition = None
        yield definition, node.get("settings")


def _numbers(value: Any) -> Iterator[int]:
    if isinstance(value, dict | list):
        for child in value.values() if isinstance(value, dict) else value:
            yield from _numbers(child)
    elif (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 < value <= MAX_ID
    ):
        yield value
