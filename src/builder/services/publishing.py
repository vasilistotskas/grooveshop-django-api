"""Releases: the one write that reaches the public storefront.

A publish, a single-version publish, a rollback and the check of what a
publish would do. Creating a release is what moves the store's cache
generation and the ``builder`` cache surface (``tenant.signals``,
``builder.cache_surfaces``), and rebuilds the reference index and the page
text of what it holds.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from django import db
from django.db import transaction
from django.db.models import Max
from django.utils import translation
from django.utils.translation import gettext as _
lazy from django_stubs_ext import StrOrPromise

from builder import page_text, references, storefront, validation
from builder.errors import DocumentInvalid, Issue, NotFoundError
from builder.forms import form_issues
from builder.models import (
    BuilderDocument,
    BuilderRelease,
    BuilderVersion,
    VersionKind,
)
from builder.services.access import (
    CHANGE_PERMISSION,
    PUBLISH_PERMISSION,
    require_permission,
)
from builder.services.drafts import check_reviewed, locked, new_version
from builder.services.releases import published_versions
from builder.services.review import (
    current_catalogue,
    issues_of,
    stored_catalogue,
    stored_issues,
    stored_refusals,
    stored_versions,
)
from builder.stored import kept_of
from core.utils.i18n import store_language
from tenant.staff_actors import agent_client, staff_id


def lock_release_sequence() -> None:
    """Serialise release creation per store: two publishes of different
    documents would otherwise both take the next number."""
    with db.connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"builder_release:{db.connection.schema_name}"],
        )


def create_release(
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
    page_text.rebuild(release)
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
        issues, validated = issues_of(
            document.key,
            document.draft,
            document.draft_i18n,
            catalogue,
            kept=kept_of(document.draft),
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
    catalogue = current_catalogue()
    problems: list[Issue] = []
    checked: dict[str, validation.Validated] = {}
    with transaction.atomic():
        documents = _publish_documents(wanted, lock=False)
        for document in documents:
            issues, validated = issues_of(
                document.key,
                document.draft,
                document.draft_i18n,
                catalogue,
                kept=kept_of(document.draft),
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


def release_again(note: StrOrPromise) -> BuilderRelease | None:
    """A new release of the versions the current one holds, for a command that
    rewrote them in place: the public read is cached per release, so this is
    what brings the rewrite to visitors, through the store's cache generation
    like any release. ``None`` where nothing has been released."""
    lock_release_sequence()
    versions = published_versions()
    if not versions:
        return None
    with translation.override(store_language()):
        return create_release(None, versions, note=str(note))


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
    catalogue = current_catalogue()
    with transaction.atomic():
        lock_release_sequence()
        documents, checked = validated_drafts(
            wanted, catalogue, reviewed=reviewed
        )

        previous = published_versions()
        versions = dict(previous)
        for document in documents:
            version = new_version(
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
        release = create_release(staff_id(user), versions, note=note)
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
    when it renders, so it is not validated again; its references are, as for
    any publish, and so are its forms, which a checkpoint may hold unfinished
    (``forms.form_issues``), its page's anchor and that the storefront still
    has its blocks (``review.stored_issues``)."""
    require_permission(user, PUBLISH_PERMISSION)
    # A version never changes: what it names, and so whether the catalogue
    # is needed, is known before the lock.
    stored_id, stored_refs = (
        BuilderVersion.objects.filter(document__key=key, number=number)
        .values_list("pk", "refs")
        .first()
    ) or (0, {})
    catalogue = references.catalogue_for(stored_refs) or stored_catalogue(
        stored_versions({key: stored_id}), stored_issues
    )
    with transaction.atomic():
        lock_release_sequence()
        document = locked(key)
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
        problems = [
            replace(issue, document=key)
            for issue in (
                *validation.check_references(version.refs, catalogue),
                *form_issues(version.data),
            )
        ] + stored_refusals(
            stored_versions({key: version.pk}), catalogue, stored_issues
        )
        if problems:
            raise DocumentInvalid(problems)
        release = create_release(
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


def _repointed(
    versions: Mapping[str, int], served: Mapping[str, int]
) -> dict[str, int]:
    """Those of *versions* that *served*, the current release's, does not hold
    already."""
    return {k: pk for k, pk in versions.items() if served.get(k) != pk}


def rollback(user: Any, *, release_id: int, note: str = "") -> BuilderRelease:
    """A new release pointing at the versions of an older one. History is
    never rewritten, and the older versions need no validation: they were
    valid when they were released. Two things are asked of each document the
    rollback changes (``review.stored_issues``): a version from before its page
    had an anchor would publish the page without its working part, and one with
    a block the storefront has no more would publish it without that."""
    require_permission(user, PUBLISH_PERMISSION)
    older = (
        BuilderRelease.objects.filter(pk=release_id)
        .values_list("versions", flat=True)
        .first()
    )
    catalogue = stored_catalogue(
        stored_versions(_repointed(older or {}, published_versions())),
        stored_issues,
    )
    with transaction.atomic():
        lock_release_sequence()
        target = BuilderRelease.objects.filter(pk=release_id).first()
        if target is None:
            raise NotFoundError(_("There is no such release."))
        served = published_versions()
        if dict(target.versions) == served:
            raise DocumentInvalid(
                [
                    Issue(
                        path="/release",
                        code="nothing_to_publish",
                        message=_("That release is already the current one."),
                    )
                ]
            )
        if refused := stored_refusals(
            stored_versions(_repointed(target.versions, served)),
            catalogue,
            stored_issues,
        ):
            raise DocumentInvalid(refused)
        release = create_release(
            staff_id(user),
            dict(target.versions),
            note=note,
            rolled_back_from=target,
        )
        # The store no longer serves these as they are being edited: another
        # version, or none where the older release had no such page yet.
        changed = {
            key
            for key in served.keys() | target.versions.keys()
            if served.get(key) != target.versions.get(key)
        }
        BuilderDocument.objects.filter(key__in=changed).update(
            published_revision=None
        )
    return release
