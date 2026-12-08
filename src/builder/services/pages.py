"""Deleting a page.

A page is the one document that can go. One that is released leaves the
store with a new release, in the same transaction.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.utils.translation import gettext as _

from builder import references
from builder.errors import DocumentInvalid, Issue
from builder.models import DocumentKind, ReferenceKind, kind_of_key
from builder.services.access import DELETE_PERMISSION, require_permission
from builder.services.drafts import check_revision, locked
from builder.services.publishing import create_release, lock_release_sequence
from builder.services.releases import published_versions
from tenant.staff_actors import staff_id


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
        lock_release_sequence()
        document = locked(key)
        check_revision(document, expected_revision)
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
            create_release(
                staff_id(user),
                {k: v for k, v in previous.items() if k != key},
                note=_("Page deleted"),
            )
