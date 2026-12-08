"""Which release the store serves now.

The reads every other module of ``builder.services`` starts from: the
current release and the version each of its documents points at. They sit
below drafts and publishing because both need them.
"""

from __future__ import annotations

from builder.models import BuilderRelease, BuilderVersion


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
