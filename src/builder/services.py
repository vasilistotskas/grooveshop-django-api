"""Every write of the page builder's data.

One path for the editor's save, checkpoint, restore, discard, publish and
rollback: permission first, then validation against the storefront's
catalogue (refused when the storefront cannot answer), then the write. The
release is the one thing that reaches the public storefront, so creating
one is what moves the store's cache generation and the ``builder`` cache
surface (``tenant.signals``, ``builder.cache_surfaces``); a draft save purges
nothing, because no public read touches a draft.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.db.models import Max, Q
from django.utils.translation import gettext as _

from builder import (
    page_text,
    presence,
    published,
    references,
    storefront,
    validation,
)
from builder.errors import (
    AgentCannotPublish,
    AssistantIsTheEditors,
    DocumentInvalid,
    Issue,
    NotFoundError,
    RevisionConflict,
    StorefrontUnavailableError,
)
from builder.models import (
    BuilderDocument,
    BuilderRelease,
    BuilderScheduledPublish,
    BuilderVersion,
    DocumentKind,
    ReferenceKind,
    ScheduleStatus,
    VersionKind,
    empty_document,
    kind_of_key,
)
from core.storefront import StorefrontUnavailable
from core.utils.i18n import available_language_codes
from tenant.auth_backends import TenantRolePermissionBackend
from tenant.features import feature_on
from tenant.membership import bound_tenant
from tenant.staff_actors import StaffRef, agent_client, staff_id

VIEW_PERMISSION = "builder.view_builderdocument"
CHANGE_PERMISSION = "builder.change_builderdocument"
PUBLISH_PERMISSION = "builder.add_builderrelease"
DELETE_PERMISSION = "builder.delete_builderdocument"

#: What an AI app is refused whatever its person's role: each of these
#: changes what visitors see (deleting a released page is a release too).
AGENT_REFUSED_PERMISSIONS = frozenset({PUBLISH_PERMISSION, DELETE_PERMISSION})

#: ``If-Match`` of a document that does not exist yet.
NEW_DOCUMENT_REVISION = 0


def require_person(user: Any) -> None:
    """Refuse an AI app what only a person may do (``agent_cannot_publish``).

    An AI app edits drafts and nothing more: a release, a schedule, a
    rollback or a page deletion puts its work in front of visitors, and
    that stays a person's decision.
    """
    if agent_client(user) is not None:
        raise AgentCannotPublish()


def require_permission(user: Any, permission: str) -> None:
    """*user* may do what *permission* names, or the request is refused.

    An AI app's token is refused every permission in
    ``AGENT_REFUSED_PERMISSIONS``, and the rest is decided by its person's
    store role alone: ``has_perm``'s superuser short-circuit would hand a
    platform superuser's AI app every permission (``agent.staff``).
    """
    if agent_client(user) is not None:
        if permission in AGENT_REFUSED_PERMISSIONS:
            require_person(user)
        if not TenantRolePermissionBackend().has_perm(user, permission):
            raise PermissionDenied
        return
    if not user.has_perm(permission):
        raise PermissionDenied


def staff_summary(actor: Any) -> dict[str, Any] | None:
    """``{id, name}`` of a staff member for a response, or ``None``."""
    if actor is None:
        return None
    name = (
        actor.get_full_name().strip() if hasattr(actor, "get_full_name") else ""
    )
    return {"id": actor.pk, "name": name or actor.get_username()}


def _catalogue() -> storefront.Catalogue:
    try:
        return storefront.fetch_catalogue(connection.schema_name)
    except StorefrontUnavailable as exc:
        raise StorefrontUnavailableError() from exc


def offered_catalogue() -> dict[str, Any]:
    """What this store's documents are validated against, for an AI app
    that writes them: the storefront's catalogue as it answered it, less
    the blocks whose store feature is off or unknown here (a save refuses
    introducing one, ``feature_disabled`` / ``unknown_feature``; a stored
    one is kept), and the limits from settings that a document is held to,
    and its languages: the one a draft's settings are written in
    (``base``), those its ``i18n`` overlay may hold (``overlays``), the
    platform's, whatever the store's own default language, and those the
    store serves (``served``, ``Tenant.served_locales``): a text is written
    in ``base`` and in each served overlay, the other overlays may stay
    empty. Refused like a save
    when the storefront cannot answer."""
    catalogue = _catalogue()

    def offered(raw: dict[str, Any]) -> bool:
        feature = raw.get("feature")
        if feature is None:
            return True
        try:
            return feature_on(feature)
        except KeyError:
            return False

    return {
        "catalogue": {
            **catalogue.payload,
            "blocks": [
                raw for raw in catalogue.payload["blocks"] if offered(raw)
            ],
        },
        "limits": {
            "max_sections_per_document": (
                settings.BUILDER_MAX_SECTIONS_PER_DOCUMENT
            ),
            "max_blocks_per_node": settings.BUILDER_MAX_BLOCKS_PER_NODE,
            "max_depth": settings.BUILDER_MAX_DEPTH,
            "max_document_bytes": settings.BUILDER_MAX_DOCUMENT_BYTES,
        },
        "languages": {
            "base": settings.PARLER_DEFAULT_LANGUAGE_CODE,
            "overlays": sorted(
                available_language_codes()
                - {settings.PARLER_DEFAULT_LANGUAGE_CODE}
            ),
            "served": sorted(bound_tenant().served_locales),
        },
    }


def _issues(
    key: str,
    data: Any,
    i18n: Any,
    catalogue: storefront.Catalogue,
    *,
    kept: Mapping[str, str],
) -> tuple[list[Issue], validation.Validated | None]:
    return validation.validate_document(
        key=key,
        data=data,
        i18n=i18n,
        catalogue=catalogue,
        feature_on=feature_on,
        kept=kept,
    )


def _validated(
    key: str,
    data: Any,
    i18n: Any,
    catalogue: storefront.Catalogue,
    *,
    kept: Mapping[str, str],
) -> validation.Validated:
    issues, validated = _issues(key, data, i18n, catalogue, kept=kept)
    if validated is None:
        raise DocumentInvalid(issues)
    return validated


def preview(
    user: Any,
    *,
    page_key: str,
    locale: str,
    copies: dict[str, tuple[Any, Any]],
) -> dict[str, Any] | None:
    """The page *page_key* as the public read would answer it if the
    editor's unsaved working copies *copies* (``{key: (draft, i18n)}``)
    were released now, resolved through ``published.preview``. Each copy is
    validated like a draft save (references are not checked, as on a save)
    and nothing is stored. ``None`` when the page does not exist."""
    require_permission(user, VIEW_PERMISSION)
    if len(copies) > settings.BUILDER_PREVIEW_MAX_DOCUMENTS:
        raise DocumentInvalid(
            [
                Issue(
                    path="/documents",
                    code="too_many_documents",
                    message=_(
                        "A preview can carry at most %(limit)s documents."
                    )
                    % {"limit": settings.BUILDER_PREVIEW_MAX_DOCUMENTS},
                )
            ]
        )
    sources: dict[str, published.Source] = {}
    if copies:
        catalogue = _catalogue()
        stored = dict(
            BuilderDocument.objects.filter(key__in=copies).values_list(
                "key", "draft"
            )
        )
        problems: list[Issue] = []
        for key, (draft, i18n) in copies.items():
            issues, validated = _issues(
                key,
                draft,
                i18n,
                catalogue,
                kept=validation.node_types(stored.get(key)),
            )
            problems.extend(replace(issue, document=key) for issue in issues)
            if validated is not None:
                sources[key] = published.Source(validated.data, validated.i18n)
        if problems:
            raise DocumentInvalid(problems)
    return published.preview(page_key, locale, sources)


def heartbeat(
    user: Any, *, documents: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """Record that *user* has *documents* open and answer who else has
    each of them (``builder.presence``). Any role that may look may say so."""
    require_permission(user, VIEW_PERMISSION)
    actor = staff_summary(user)
    assert actor is not None  # an authenticated staff identity
    return presence.heartbeat(
        staff=actor["id"], name=actor["name"], documents=documents
    )


def leave_presence(user: Any) -> None:
    require_permission(user, VIEW_PERMISSION)
    presence.leave(user.pk)


def current_release() -> BuilderRelease | None:
    return BuilderRelease.objects.order_by("-number").first()


def published_versions() -> dict[str, int]:
    release = current_release()
    return dict(release.versions) if release else {}


def published_numbers() -> dict[str, int]:
    """``{document key: version number}`` of the current release."""
    ids = published_versions()
    numbers = dict(
        BuilderVersion.objects.filter(pk__in=ids.values()).values_list(
            "pk", "number"
        )
    )
    return {key: numbers[pk] for key, pk in ids.items() if pk in numbers}


def _locked(key: str) -> BuilderDocument:
    document = (
        BuilderDocument.objects.select_for_update().filter(key=key).first()
    )
    if document is None:
        raise NotFoundError(_("There is no such document."))
    return document


def _conflict(document: BuilderDocument) -> RevisionConflict:
    return RevisionConflict(
        current_revision=document.draft_revision,
        updated_by=staff_summary(document.updated_by_staff),
        updated_at=document.updated_at.isoformat(),
    )


def _check_revision(document: BuilderDocument, expected: int) -> None:
    if document.draft_revision != expected:
        raise _conflict(document)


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
        _check_revision(document, reviewed[document.key])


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


def _create_document(key: str, kind: DocumentKind) -> BuilderDocument:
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
        raise _conflict(_locked(key)) from None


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
    catalogue = _catalogue()

    with transaction.atomic():
        existing = (
            BuilderDocument.objects.select_for_update().filter(key=key).first()
        )
        kept = (
            validation.node_types(existing.draft)
            if existing is not None
            else {}
        )
        validated = _validated(key, draft, i18n, catalogue, kept=kept)
        assert kind is not None  # an invalid key is an issue above
        if existing is None:
            if expected_revision != NEW_DOCUMENT_REVISION:
                raise NotFoundError(_("There is no such document."))
            document = _create_document(key, kind)
        elif expected_revision == NEW_DOCUMENT_REVISION:
            raise _conflict(existing)
        else:
            document = existing
            _check_revision(document, expected_revision)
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
            _new_version(
                user,
                document,
                validated,
                kind=VersionKind.CHECKPOINT,
                note="",
                catalogue_hash=catalogue.hash,
                assistant=assistant,
            )
            prune_unreleased_checkpoints(document)
    return document


def _new_version(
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
        agent=agent_client(user) or "",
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
    """
    person = document.updated_by_staff_id
    _new_version(
        StaffRef(person) if person is not None else None,
        document,
        _validated(
            document.key,
            document.draft,
            document.draft_i18n,
            catalogue,
            kept=validation.node_types(document.draft),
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
    catalogue = _catalogue()
    with transaction.atomic():
        document = _locked(key)
        validated = _validated(
            key,
            document.draft,
            document.draft_i18n,
            catalogue,
            kept=validation.node_types(document.draft),
        )
        version = _new_version(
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
    when it opens the draft; publishing validates. An AI app's restore keeps
    the draft it replaces first (``_keep_before_ai``), which is checked
    against the catalogue."""
    require_permission(user, CHANGE_PERMISSION)
    catalogue = _catalogue() if agent_client(user) is not None else None
    with transaction.atomic():
        document = _locked(key)
        _check_revision(document, expected_revision)
        version = BuilderVersion.objects.filter(
            document=document, number=number
        ).first()
        if version is None:
            raise NotFoundError(_("There is no such version."))
        if catalogue is not None:
            _keep_before_ai(document, catalogue)
        _apply_draft(
            user,
            document,
            data=version.data,
            i18n=version.i18n,
            catalogue_hash=version.catalogue_hash,
        )
        document.save()
        recorded = _record_restore(user, document, version)
        if recorded or catalogue is not None:
            prune_unreleased_checkpoints(document)
    return document


def _record_restore(
    user: Any, document: BuilderDocument, version: BuilderVersion
) -> bool:
    """Record *version*, just put back as the draft, as a new version of
    kind ``restore`` naming it, unless the newest version already holds
    that content. Returns whether one was recorded. The caller holds the
    document's lock."""
    latest = document.versions.order_by("-number").first()
    if latest is not None and latest.content_hash == version.content_hash:
        return False
    BuilderVersion.objects.create(
        document=document,
        number=(latest.number if latest else 0) + 1,
        kind=VersionKind.RESTORE,
        data=version.data,
        i18n=version.i18n,
        block_types=version.block_types,
        refs=version.refs,
        catalogue_hash=version.catalogue_hash,
        content_hash=version.content_hash,
        size_bytes=version.size_bytes,
        created_by_staff_id=staff_id(user),
        agent=agent_client(user) or "",
        restored_from=version.number,
    )
    return True


def discard_draft(
    user: Any, *, key: str, expected_revision: int
) -> BuilderDocument:
    """Throw the draft away: it becomes what is published (empty for a
    document never published). An AI app's discard keeps the draft it
    throws away first (``_keep_before_ai``) and records the draft it
    leaves as its own version, the published one restored (or the empty
    document as a checkpoint), like every write of an app: the next app
    write then finds its draft held and freezes nothing in the person's
    name, so an app's discards never push out a person's saves."""
    require_permission(user, CHANGE_PERMISSION)
    catalogue = _catalogue() if agent_client(user) is not None else None
    with transaction.atomic():
        document = _locked(key)
        _check_revision(document, expected_revision)
        if catalogue is not None:
            _keep_before_ai(document, catalogue)
        version_id = published_versions().get(key)
        version = BuilderVersion.objects.filter(pk=version_id).first()
        _apply_draft(
            user,
            document,
            data=version.data if version else empty_document(),
            i18n=version.i18n if version else {},
            catalogue_hash=version.catalogue_hash if version else "",
        )
        document.published_revision = (
            document.draft_revision if version else None
        )
        document.save()
        if catalogue is not None:
            if version is not None:
                _record_restore(user, document, version)
            else:
                _new_version(
                    user,
                    document,
                    _validated(key, empty_document(), {}, catalogue, kept={}),
                    kind=VersionKind.CHECKPOINT,
                    note="",
                    catalogue_hash=catalogue.hash,
                )
            prune_unreleased_checkpoints(document)
    return document


def _lock_release_sequence() -> None:
    """Serialise release creation per store: two publishes of different
    documents would otherwise both take the next number."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"builder_release:{connection.schema_name}"],
        )


def _create_release(
    staff: int | None,
    versions: dict[str, int],
    *,
    note: str,
    rolled_back_from: BuilderRelease | None = None,
) -> BuilderRelease:
    release = BuilderRelease.objects.create(
        number=(BuilderRelease.objects.aggregate(top=Max("number"))["top"] or 0)
        + 1,
        versions=versions,
        published_by_staff_id=staff,
        note=note,
        rolled_back_from=rolled_back_from,
    )
    references.rebuild_index(versions)
    page_text.rebuild(versions)
    return release


@dataclass(frozen=True, slots=True)
class PublishResult:
    release: BuilderRelease
    changed: tuple[str, ...]


def _publish_documents(
    keys: Sequence[str], *, lock: bool = True
) -> list[BuilderDocument]:
    queryset = BuilderDocument.objects.filter(key__in=keys).order_by("key")
    documents = list(queryset.select_for_update() if lock else queryset)
    unknown = sorted(set(keys) - {document.key for document in documents})
    if unknown:
        raise NotFoundError(
            _("There is no such document: %(keys)s.")
            % {"keys": ", ".join(unknown)}
        )
    return documents


def validated_drafts(
    keys: Sequence[str],
    catalogue: storefront.Catalogue,
    *,
    reviewed: Mapping[str, int],
    lock: bool = True,
) -> tuple[list[BuilderDocument], dict[str, validation.Validated]]:
    """The locked documents of *keys* with every draft validated in full,
    references included. One problem anywhere is a ``DocumentInvalid``
    listing every problem with its document. The caller holds the
    transaction; ``lock=False`` reads without taking the row locks, for a
    check that writes nothing. *reviewed* is checked first
    (``check_reviewed``): a person sees a newer draft before its problems."""
    documents = _publish_documents(keys, lock=lock)
    check_reviewed(documents, reviewed)
    problems: list[Issue] = []
    checked: dict[str, validation.Validated] = {}
    for document in documents:
        issues, validated = _issues(
            document.key,
            document.draft,
            document.draft_i18n,
            catalogue,
            kept=validation.node_types(document.draft),
        )
        if validated is not None:
            issues = validation.check_before_release(
                document.key, validated, catalogue
            )
            checked[document.key] = validated
        problems.extend(
            replace(issue, document=document.key) for issue in issues
        )
    if problems:
        raise DocumentInvalid(problems)
    return documents, checked


@dataclass(frozen=True, slots=True)
class PublishCheck:
    """What a publish of some documents would do, found without doing it."""

    changed: tuple[str, ...]
    problems: tuple[Issue, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


def check_publish(user: Any, *, keys: Iterable[str]) -> PublishCheck:
    """What ``publish`` of *keys* would answer, writing nothing: every
    problem it would report (with its document), and the documents whose
    draft differs from the version the current release holds. Same
    permission as the publish for a person; an AI app, which never
    publishes, needs the change permission, so it can tell its person what
    a publish would answer. Takes no lock, so it never holds up a save.
    An unknown document is still a ``NotFoundError``."""
    require_permission(
        user,
        PUBLISH_PERMISSION if agent_client(user) is None else CHANGE_PERMISSION,
    )
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return PublishCheck(
            (),
            (
                Issue(
                    path="/documents",
                    code="nothing_to_publish",
                    message=_("Choose at least one document to publish."),
                ),
            ),
        )
    catalogue = _catalogue()
    problems: list[Issue] = []
    checked: dict[str, validation.Validated] = {}
    with transaction.atomic():
        documents = _publish_documents(wanted, lock=False)
        for document in documents:
            issues, validated = _issues(
                document.key,
                document.draft,
                document.draft_i18n,
                catalogue,
                kept=validation.node_types(document.draft),
            )
            if validated is not None:
                issues = validation.check_before_release(
                    document.key, validated, catalogue
                )
                checked[document.key] = validated
            problems.extend(
                replace(issue, document=document.key) for issue in issues
            )
        held = dict(
            BuilderVersion.objects.filter(
                pk__in=published_versions().values()
            ).values_list("pk", "content_hash")
        )
        previous = published_versions()
    changed = tuple(
        key
        for key in wanted
        if key in checked
        and held.get(previous.get(key, 0)) != checked[key].content_hash
    )
    if not problems and not changed:
        problems.append(
            Issue(
                path="/documents",
                code="nothing_to_publish",
                message=_("Nothing has changed since the last release."),
            )
        )
    return PublishCheck(changed, tuple(problems))


def release_documents(
    releases: Sequence[BuilderRelease],
) -> dict[int, list[dict[str, Any]]]:
    """``{release id: [{key, version_number, changed}]}``: each document a
    release holds, at which version number, and whether it differs from the
    release before it (the first release changes everything). Two queries
    for any number of releases."""
    numbers = {release.number for release in releases}
    before = {
        release.number: release
        for release in BuilderRelease.objects.filter(
            number__in={n - 1 for n in numbers}
        )
    }
    version_ids = {
        version_id
        for release in (*releases, *before.values())
        for version_id in release.versions.values()
    }
    version_numbers = dict(
        BuilderVersion.objects.filter(pk__in=version_ids).values_list(
            "pk", "number"
        )
    )
    answer: dict[int, list[dict[str, Any]]] = {}
    for release in releases:
        earlier = before.get(release.number - 1)
        held = earlier.versions if earlier is not None else {}
        answer[release.pk] = [
            {
                "key": key,
                "version_number": version_numbers[version_id],
                "changed": held.get(key) != version_id,
            }
            for key, version_id in sorted(release.versions.items())
            if version_id in version_numbers
        ]
    return answer


def release_again(note: str) -> BuilderRelease | None:
    """A new release of the versions the current one holds, for a command that
    rewrote them in place: the public read is cached per release, so this is
    what brings the rewrite to visitors, through the store's cache generation
    like any release. ``None`` where nothing has been released."""
    _lock_release_sequence()
    versions = published_versions()
    return _create_release(None, versions, note=note) if versions else None


def publish(
    user: Any,
    *,
    keys: Iterable[str],
    reviewed: Mapping[str, int],
    note: str = "",
) -> PublishResult:
    """Release the drafts of *keys* together, or none of them.

    Every draft is validated in full, references included; one problem in
    one document stops the whole publish and every problem is reported
    with its document. The release is the previous one with these keys
    pointed at their new versions, so what is not named stays as it was.
    """
    require_permission(user, PUBLISH_PERMISSION)
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        raise DocumentInvalid(
            [
                Issue(
                    path="/documents",
                    code="nothing_to_publish",
                    message=_("Choose at least one document to publish."),
                )
            ]
        )
    catalogue = _catalogue()
    with transaction.atomic():
        _lock_release_sequence()
        documents, checked = validated_drafts(
            wanted, catalogue, reviewed=reviewed
        )

        previous = published_versions()
        versions = dict(previous)
        for document in documents:
            version = _new_version(
                user,
                document,
                checked[document.key],
                kind=VersionKind.PUBLISH,
                note=note,
                catalogue_hash=catalogue.hash,
            )
            versions[document.key] = version.pk
        changed = tuple(
            key for key in wanted if versions[key] != previous.get(key)
        )
        if not changed:
            raise DocumentInvalid(
                [
                    Issue(
                        path="/documents",
                        code="nothing_to_publish",
                        message=_(
                            "Nothing has changed since the last release."
                        ),
                    )
                ]
            )
        release = _create_release(staff_id(user), versions, note=note)
        for document in documents:
            document.published_revision = document.draft_revision
            document.save(update_fields=["published_revision"])
    return PublishResult(release=release, changed=changed)


def publish_version(
    user: Any, *, key: str, number: int, note: str = ""
) -> BuilderRelease:
    """Release version *number* of document *key* alone: the previous
    release with that one key repointed, so every other document stays as
    it is. The draft is not touched, so work in progress survives; it only
    counts as published when it is exactly this version.

    The version was valid when it was made (a checkpoint is validated, a
    published one was released), and the storefront upgrades old blocks
    when it renders, so it is not checked against the catalogue again; its
    references are, as for any publish."""
    require_permission(user, PUBLISH_PERMISSION)
    with transaction.atomic():
        _lock_release_sequence()
        document = _locked(key)
        version = BuilderVersion.objects.filter(
            document=document, number=number
        ).first()
        if version is None:
            raise NotFoundError(_("There is no such version."))
        previous = published_versions()
        if previous.get(key) == version.pk:
            raise DocumentInvalid(
                [
                    Issue(
                        path="/version",
                        code="nothing_to_publish",
                        message=_("That version is already the published one."),
                        document=key,
                    )
                ]
            )
        problems = validation.check_references(version.refs)
        if problems:
            raise DocumentInvalid(
                [replace(issue, document=key) for issue in problems]
            )
        release = _create_release(
            staff_id(user), {**previous, key: version.pk}, note=note
        )
        is_draft = validation.encode(
            document.draft, document.draft_i18n
        ) == validation.encode(version.data, version.i18n)
        document.published_revision = (
            document.draft_revision if is_draft else None
        )
        document.save(update_fields=["published_revision"])
    return release


def rollback(user: Any, *, release_id: int, note: str = "") -> BuilderRelease:
    """A new release pointing at the versions of an older one. History is
    never rewritten, and the older versions need no validation: they were
    valid when they were released."""
    require_permission(user, PUBLISH_PERMISSION)
    with transaction.atomic():
        _lock_release_sequence()
        target = BuilderRelease.objects.filter(pk=release_id).first()
        if target is None:
            raise NotFoundError(_("There is no such release."))
        if dict(target.versions) == published_versions():
            raise DocumentInvalid(
                [
                    Issue(
                        path="/release",
                        code="nothing_to_publish",
                        message=_("That release is already the current one."),
                    )
                ]
            )
        release = _create_release(
            staff_id(user),
            dict(target.versions),
            note=note,
            rolled_back_from=target,
        )
        BuilderDocument.objects.filter(key__in=target.versions).update(
            published_revision=None
        )
    return release


def delete_page(user: Any, *, key: str, expected_revision: int) -> None:
    """Delete a page. One that is released leaves the store with a new
    release, in the same transaction; a page another released document
    links to is refused."""
    require_permission(user, DELETE_PERMISSION)
    if kind_of_key(key) is not DocumentKind.PAGE:
        raise DocumentInvalid(
            [
                Issue(
                    path="",
                    code="not_a_page",
                    message=_("Only a page can be deleted."),
                )
            ]
        )
    with transaction.atomic():
        _lock_release_sequence()
        document = _locked(key)
        _check_revision(document, expected_revision)
        slug = key.removeprefix(f"{DocumentKind.PAGE.value}:")
        users = sorted(
            used
            for used in references.used_by(ReferenceKind.PAGE, slug)
            if used != key
        )
        if users:
            # The message names no document: their keys are internal. The
            # client names them in its own words from ``params``.
            raise DocumentInvalid(
                [
                    Issue(
                        path="",
                        code="page_in_use",
                        message=_("Other pages or menus link to this page."),
                        params={"documents": ",".join(users)},
                    )
                ]
            )
        previous = published_versions()
        document.delete()
        if key in previous:
            _create_release(
                staff_id(user),
                {k: v for k, v in previous.items() if k != key},
                note=_("Page deleted"),
            )
