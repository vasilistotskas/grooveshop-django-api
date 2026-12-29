"""Writes of a document's draft and its history of versions.

Save, checkpoint, restore and discard, with the revision guards that make
two editors' saves (and an AI app's) refuse each other instead of
overwriting. A draft save purges nothing, because no public read touches a
draft; the release is what reaches the storefront (``builder.services.publishing``).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from django import db
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils.translation import gettext as _
from django_tenants import utils as tenant_utils
from redis.exceptions import RedisError

from builder import presence, storefront, validation
from builder.errors import (
    AssistantIsTheEditors,
    DocumentInvalid,
    Issue,
    NotFoundError,
    RevisionConflict,
)
from builder.models import (
    BuilderDocument,
    BuilderRelease,
    BuilderScheduledPublish,
    BuilderVersion,
    DocumentKind,
    ScheduleStatus,
    VersionKind,
    empty_document,
    kind_of_key,
)
from builder.services.access import (
    CHANGE_PERMISSION,
    VIEW_PERMISSION,
    require_permission,
    staff_summary,
)
from builder.services.releases import published_versions
from builder.services.review import (
    current_catalogue,
    validated_of,
    whole,
    whole_version,
)
from builder.stored import Kept, kept_of
from tenant.staff_actors import StaffRef, agent_client, staff_id

logger = logging.getLogger(__name__)

#: ``If-Match`` of a document that does not exist yet.
NEW_DOCUMENT_REVISION = 0


def _agent_name(user: Any) -> str:
    agent = agent_client(user)
    return presence.bound_agent_name(agent) if agent is not None else ""


def _note_agent_presence(user: Any, document_key: str) -> None:
    """Record an AI app's presence on *document_key* once the write commits.

    Pinned to the store's schema at registration time, and a cache failure
    never fails the committed save (the same fail-open stance as post-commit
    cache invalidation; the editor's own heartbeat still raises on Redis
    errors).
    """
    agent = agent_client(user)
    if agent is None:
        return
    actor = staff_summary(user)
    assert actor is not None  # an authenticated staff identity
    schema_name = db.connection.schema_name

    def _record() -> None:
        try:
            with tenant_utils.schema_context(schema_name):
                presence.record_agent(
                    staff=actor["id"],
                    name=actor["name"],
                    agent=agent,
                    document=document_key,
                )
        except RedisError:
            logger.warning(
                "Builder agent presence could not be recorded for %s on %s; "
                "the draft write succeeded.",
                document_key,
                schema_name,
                exc_info=True,
            )

    transaction.on_commit(_record)


def heartbeat(
    user: Any, *, documents: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """Record that *user* has *documents* open and answer who else has
    each of them (``builder.presence``). Any role that may look may say so."""
    require_permission(user, VIEW_PERMISSION)
    actor = staff_summary(user)
    assert actor is not None  # an authenticated staff identity
    return presence.heartbeat(
        staff=actor["id"],
        name=actor["name"],
        documents=documents,
        agent=agent_client(user),
    )


def leave_presence(user: Any) -> None:
    require_permission(user, VIEW_PERMISSION)
    if agent_client(user) is not None:
        return
    presence.leave(user.pk)


def locked(key: str) -> BuilderDocument:
    document = (
        BuilderDocument.objects.select_for_update().filter(key=key).first()
    )
    if document is None:
        raise NotFoundError(_("There is no such document."))
    return document


def conflict(document: BuilderDocument) -> RevisionConflict:
    return RevisionConflict(
        current_revision=document.draft_revision,
        updated_by=staff_summary(document.updated_by_staff),
        updated_at=document.updated_at.isoformat(),
        agent=document.updated_by_agent or None,
    )


def check_revision(document: BuilderDocument, expected: int) -> None:
    if document.draft_revision != expected:
        raise conflict(document)


def check_reviewed(
    documents: Sequence[BuilderDocument], reviewed: Mapping[str, int]
) -> None:
    """Refuse to publish, schedule or share a draft that moved since its
    person reviewed it: *reviewed* is each document's ``draftRevision`` as
    they saw it, and must name exactly *documents*. An AI app's save that
    lands between the person's last look and their click is then theirs to
    see first (409 ``revision_conflict``), never released in their name.
    The caller holds the documents' locks."""
    if set(reviewed) != {document.key for document in documents}:
        raise DocumentInvalid(
            [
                Issue(
                    path="/revisions",
                    code="revisions_mismatch",
                    message=_(
                        "Name the reviewed revision of exactly the "
                        "documents chosen."
                    ),
                )
            ]
        )
    for document in documents:
        check_revision(document, reviewed[document.key])


def _apply_draft(
    user: Any,
    document: BuilderDocument,
    *,
    data: dict[str, Any],
    i18n: dict[str, Any],
    catalogue_hash: str,
) -> None:
    """Set the draft and move its revision; the caller saves."""
    document.draft = data
    document.draft_i18n = i18n
    document.draft_catalogue_hash = catalogue_hash
    document.draft_revision += 1
    document.updated_by_staff = user
    document.updated_by_agent = _agent_name(user)


def _refuse_unserved_page(key: str, catalogue: storefront.Catalogue) -> None:
    """A page whose key has no address of its own (``Catalogue.takes_page``)
    would be created, edited and published and never shown, or shown in place
    of the storefront's page of that name: refused with why, before it exists.
    A page already stored is left as it is."""
    slug = key.partition(":")[2]
    if catalogue.takes_page(slug):
        return
    message = (
        _(
            "%(slug)s is one of the storefront's own pages. Edit that page "
            "instead of making another with its name."
        )
        if slug in catalogue.templates
        else _(
            "No address serves the page key %(slug)s: it is a name the "
            "storefront already uses. Choose another."
        )
        if catalogue.has_page_slug_shape(slug)
        else _(
            "No address serves the page key %(slug)s: use lowercase letters, "
            "digits and hyphens only."
        )
    )
    raise DocumentInvalid(
        [
            Issue(
                path="",
                code="page_address_not_served",
                message=message % {"slug": slug},
            )
        ]
    )


def create_document(key: str, kind: DocumentKind) -> BuilderDocument:
    """A new document; a deleted page of that key is brought back."""
    deleted = (
        BuilderDocument.objects.deleted_only()
        .select_for_update()
        .filter(key=key)
    ).first()
    if deleted is not None:
        deleted.restore()
        deleted.draft = empty_document()
        deleted.draft_i18n = {}
        return deleted
    if (
        kind is DocumentKind.PAGE
        and BuilderDocument.objects.filter(kind=DocumentKind.PAGE).count()
        >= settings.BUILDER_MAX_PAGES
    ):
        raise DocumentInvalid(
            [
                Issue(
                    path="",
                    code="too_many_pages",
                    message=_("A store can have at most %(limit)s pages.")
                    % {"limit": settings.BUILDER_MAX_PAGES},
                )
            ]
        )
    try:
        with transaction.atomic():
            return BuilderDocument.objects.create(
                key=key, kind=kind, draft_revision=NEW_DOCUMENT_REVISION
            )
    except IntegrityError:
        raise conflict(locked(key)) from None


def save_draft(
    user: Any,
    *,
    key: str,
    draft: Any,
    i18n: Any,
    expected_revision: int,
    assistant: bool = False,
) -> BuilderDocument:
    """Store the editor's working copy of document *key*.

    *expected_revision* is the revision the editor loaded
    (``NEW_DOCUMENT_REVISION`` for a document that does not exist yet); a
    save made against another revision is refused with the current one and
    who saved it. The document is validated in full, so every draft is
    one the editor could publish apart from the references (checked at
    publish: a product deleted since is not the merchant's mistake).
    Saving what is already stored changes nothing, so a repeated autosave
    does not move the revision.

    An AI app's save, and a person's save of a change they kept from the
    editor's assistant (*assistant*), is also recorded as a version
    credited to the AI, after the draft it replaces (``_keep_before_ai``):
    the history shows what the AI changed, and each change can be undone.
    """
    require_permission(user, CHANGE_PERMISSION)
    agent = agent_client(user) is not None
    if assistant and agent:
        raise AssistantIsTheEditors()
    credited = agent or assistant
    kind = kind_of_key(key)
    catalogue = current_catalogue()

    with transaction.atomic():
        existing = (
            BuilderDocument.objects.select_for_update().filter(key=key).first()
        )
        # Before what the page holds: no content makes a refused name do.
        if existing is None and kind is DocumentKind.PAGE:
            _refuse_unserved_page(key, catalogue)
        kept = kept_of(existing.draft) if existing is not None else Kept()
        validated = validated_of(key, draft, i18n, catalogue, kept=kept)
        assert kind is not None  # an invalid key is an issue above
        if existing is None:
            if expected_revision != NEW_DOCUMENT_REVISION:
                raise NotFoundError(_("There is no such document."))
            document = create_document(key, kind)
        elif expected_revision == NEW_DOCUMENT_REVISION:
            raise conflict(existing)
        else:
            document = existing
            check_revision(document, expected_revision)
            if validation.encode(
                document.draft, document.draft_i18n
            ) == validation.encode(validated.data, validated.i18n):
                return document
            if credited:
                _keep_before_ai(document, catalogue)
        _apply_draft(
            user,
            document,
            data=validated.data,
            i18n=validated.i18n,
            catalogue_hash=catalogue.hash,
        )
        document.save()
        if credited:
            new_version(
                user,
                document,
                validated,
                kind=VersionKind.CHECKPOINT,
                note="",
                catalogue_hash=catalogue.hash,
                assistant=assistant,
            )
            prune_unreleased_checkpoints(document)
        _note_agent_presence(user, document.key)
    return document


def new_version(
    user: Any,
    document: BuilderDocument,
    validated: validation.Validated,
    *,
    kind: VersionKind,
    note: str,
    catalogue_hash: str,
    assistant: bool = False,
) -> BuilderVersion:
    """The version holding *validated*: the newest one when it already
    holds exactly this content, else a new one. The document row is
    locked by the caller, so numbers cannot collide. *assistant* credits
    it to the editor's assistant, whose change the person kept."""
    latest = document.versions.order_by("-number").first()
    if latest is not None and latest.content_hash == validated.content_hash:
        return latest
    return BuilderVersion.objects.create(
        document=document,
        number=(latest.number if latest else 0) + 1,
        kind=kind,
        data=validated.data,
        i18n=validated.i18n,
        block_types=validated.block_types,
        refs=validated.refs,
        catalogue_hash=catalogue_hash,
        content_hash=validated.content_hash,
        size_bytes=validated.size_bytes,
        created_by_staff_id=staff_id(user),
        agent=_agent_name(user),
        assistant=assistant,
        note=note,
    )


def _keep_before_ai(
    document: BuilderDocument, catalogue: storefront.Catalogue
) -> None:
    """Freeze the draft an AI change is about to replace (an AI app's write,
    or a change kept from the editor's assistant), unless the newest version
    already holds it, so the person can always go back to their own work.

    It is credited to whoever saved the draft last, as a person: every AI
    write leaves a version equal to the draft, so a draft no version holds
    was last saved by a person. The caller holds the document's lock.

    A draft from before its page had an anchor is frozen with it
    (``review.whole``): the AI's change is judged by what it holds, never
    refused for what the draft before it lacked.
    """
    person = document.updated_by_staff_id
    draft = whole(document.key, document.draft, catalogue)
    new_version(
        StaffRef(person) if person is not None else None,
        document,
        validated_of(
            document.key,
            draft,
            document.draft_i18n,
            catalogue,
            kept=kept_of(draft),
        ),
        kind=VersionKind.CHECKPOINT,
        note="",
        catalogue_hash=catalogue.hash,
    )


def prune_unreleased_checkpoints(document: BuilderDocument) -> int:
    """Delete the oldest named saves and restores no release points at,
    keeping ``BUILDER_UNRELEASED_CHECKPOINTS_KEPT`` of a person's and
    ``BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT`` of the AI's (an app's, or
    changes kept from the editor's assistant), counted apart: the AI's
    many small edits never push out a person's saves or the draft of theirs
    frozen before the AI wrote. Returns how many went."""
    released = {
        int(version_id)
        for versions in BuilderRelease.objects.values_list(
            "versions", flat=True
        )
        for version_id in versions.values()
    }
    released |= {
        int(version_id)
        for versions in BuilderScheduledPublish.objects.filter(
            status=ScheduleStatus.PENDING
        ).values_list("versions", flat=True)
        for version_id in versions.values()
    }
    unreleased = BuilderVersion.objects.filter(
        document=document,
        kind__in=(VersionKind.CHECKPOINT, VersionKind.RESTORE),
    ).exclude(pk__in=released)
    by_ai = Q(assistant=True) | ~Q(agent="")
    stale = [
        *unreleased.exclude(by_ai)
        .order_by("-number")
        .values_list("pk", flat=True)[
            settings.BUILDER_UNRELEASED_CHECKPOINTS_KEPT :
        ],
        *unreleased.filter(by_ai)
        .order_by("-number")
        .values_list("pk", flat=True)[
            settings.BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT :
        ],
    ]
    if not stale:
        return 0
    return BuilderVersion.objects.filter(pk__in=stale).delete()[0]


def create_checkpoint(user: Any, *, key: str, note: str = "") -> BuilderVersion:
    """A named save: freeze the current draft as a version. Autosaves
    never make one."""
    require_permission(user, CHANGE_PERMISSION)
    catalogue = current_catalogue()
    with transaction.atomic():
        document = locked(key)
        validated = validated_of(
            key,
            document.draft,
            document.draft_i18n,
            catalogue,
            kept=kept_of(document.draft),
        )
        version = new_version(
            user,
            document,
            validated,
            kind=VersionKind.CHECKPOINT,
            note=note,
            catalogue_hash=catalogue.hash,
        )
        prune_unreleased_checkpoints(document)
    return version


def restore_version(
    user: Any, *, key: str, number: int, expected_revision: int
) -> BuilderDocument:
    """Put version *number* back as the DRAFT, and record it as a new
    version of kind ``restore`` that names *number* (``restored_from``), so
    the history can say "restored from version N". When the newest version
    already holds that content nothing new is recorded, like a named save of
    unchanged content. It is not checked against the catalogue: the
    storefront may have moved on since, and the editor upgrades old blocks
    when it opens the draft; publishing validates. A version from before its
    page had an anchor gets it (``review.whole_version``). An AI
    app's restore keeps the draft it replaces first (``_keep_before_ai``),
    which is checked against the catalogue."""
    require_permission(user, CHANGE_PERMISSION)
    catalogue = current_catalogue() if agent_client(user) is not None else None
    with transaction.atomic():
        document = locked(key)
        check_revision(document, expected_revision)
        version = BuilderVersion.objects.filter(
            document=document, number=number
        ).first()
        if version is None:
            raise NotFoundError(_("There is no such version."))
        if catalogue is not None:
            _keep_before_ai(document, catalogue)
        held = whole_version(version, catalogue)
        _apply_draft(
            user,
            document,
            data=held.data,
            i18n=held.i18n,
            catalogue_hash=version.catalogue_hash,
        )
        document.save()
        recorded = _record_restore(user, document, version, held)
        if recorded or catalogue is not None:
            prune_unreleased_checkpoints(document)
        _note_agent_presence(user, document.key)
    return document


def _record_restore(
    user: Any,
    document: BuilderDocument,
    version: BuilderVersion,
    held: validation.Validated,
) -> bool:
    """Record *version*, just put back as the draft (*held*), as a new version
    of kind ``restore`` naming it, unless the newest version already holds
    that content. Returns whether one was recorded. The caller holds the
    document's lock."""
    latest = document.versions.order_by("-number").first()
    if latest is not None and latest.content_hash == held.content_hash:
        return False
    BuilderVersion.objects.create(
        document=document,
        number=(latest.number if latest else 0) + 1,
        kind=VersionKind.RESTORE,
        data=held.data,
        i18n=held.i18n,
        block_types=held.block_types,
        refs=held.refs,
        catalogue_hash=version.catalogue_hash,
        content_hash=held.content_hash,
        size_bytes=held.size_bytes,
        created_by_staff_id=staff_id(user),
        agent=_agent_name(user),
        restored_from=version.number,
    )
    return True


def discard_draft(
    user: Any, *, key: str, expected_revision: int
) -> BuilderDocument:
    """Throw the draft away: it becomes what is published (empty for a
    document never published), with its page's anchor when that lacks it
    (``review.whole``): the draft then differs from what is published.
    An AI app's discard keeps the draft it throws away first
    (``_keep_before_ai``) and records the draft it leaves as its own
    version, the published one restored (or the empty document as a
    checkpoint), like every write of an app: the next app write then finds
    its draft held and freezes nothing in the person's name, so an app's
    discards never push out a person's saves."""
    require_permission(user, CHANGE_PERMISSION)
    catalogue = current_catalogue() if agent_client(user) is not None else None
    with transaction.atomic():
        document = locked(key)
        check_revision(document, expected_revision)
        if catalogue is not None:
            _keep_before_ai(document, catalogue)
        version_id = published_versions().get(key)
        version = BuilderVersion.objects.filter(pk=version_id).first()
        held = whole_version(version, catalogue) if version else None
        _apply_draft(
            user,
            document,
            data=held.data if held else whole(key, empty_document(), catalogue),
            i18n=held.i18n if held else {},
            catalogue_hash=version.catalogue_hash if version else "",
        )
        document.published_revision = (
            document.draft_revision
            if version and held and held.content_hash == version.content_hash
            else None
        )
        document.save()
        if catalogue is not None:
            if version is not None and held is not None:
                _record_restore(user, document, version, held)
            else:
                new_version(
                    user,
                    document,
                    validated_of(
                        key,
                        document.draft,
                        {},
                        catalogue,
                        kept=Kept(),
                    ),
                    kind=VersionKind.CHECKPOINT,
                    note="",
                    catalogue_hash=catalogue.hash,
                )
            prune_unreleased_checkpoints(document)
        _note_agent_presence(user, document.key)
    return document
