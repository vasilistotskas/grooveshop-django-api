"""A block the storefront no longer has comes back from no stored copy.

A version is kept for ever as it was made. Once the builder drops a block, one
that holds it draws an empty page, and the editor does not open it: nothing
puts it back as the draft or releases it, and a run that moves the stored
documents to the current blocks leaves it where it is.
"""

from __future__ import annotations

import contextlib
from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
import requests
from django.core.management import call_command
from django.utils import timezone

from builder import scheduling
from builder.errors import DocumentInvalid, StorefrontUnavailableError
from builder.models import (
    BuilderDocument,
    BuilderRelease,
    BuilderScheduledPublish,
    BuilderVersion,
)
from builder.services import drafts, publishing
from builder.storefront import clear_catalogue_cache
from tests.utils.builder import (
    default_blocks,
    document,
    reviewed_now,
    section,
)

pytestmark = pytest.mark.django_db

ABOUT = "template:about"
POSTER = {
    **next(b for b in default_blocks() if b["type"] == "banner"),
    "type": "poster",
}
REFUSED = [(ABOUT, "/sections", "unknown_block_type", {"type": "poster"})]


def save(admin, type_: str, revision: int, **settings: str) -> None:
    drafts.save_draft(
        admin,
        key=ABOUT,
        draft=document(("a", section(type_, settings))),
        i18n={},
        expected_revision=revision,
    )


def publish(admin) -> BuilderRelease:
    return publishing.publish(
        admin, keys=[ABOUT], reviewed=reviewed_now(ABOUT)
    ).release


def refusals(error) -> list[tuple]:
    return [(i.document, i.path, i.code, i.params) for i in error.value.issues]


@pytest.fixture
def poster(admin, catalogue, features_on):
    """Version 1 of the about page is a poster and version 2 a banner, both
    released; then the storefront drops the poster."""
    catalogue.blocks.append(POSTER)
    save(admin, "poster@1", 0)
    publish(admin)
    save(admin, "banner@1", 1)
    publish(admin)
    catalogue.blocks = [b for b in catalogue.blocks if b["type"] != "poster"]
    catalogue.hash = f"{catalogue.hash}-no-poster"
    clear_catalogue_cache()


def test_it_is_not_put_back_as_the_draft(admin, poster):
    with pytest.raises(DocumentInvalid) as refused:
        drafts.restore_version(admin, key=ABOUT, number=1, expected_revision=2)

    assert [(None, *problem[1:]) for problem in REFUSED] == refusals(refused)
    assert BuilderDocument.objects.get(key=ABOUT).draft == document(
        ("a", section("banner@1"))
    )


def test_it_is_not_released_again(admin, poster):
    first = BuilderRelease.objects.get(number=1)

    with pytest.raises(DocumentInvalid) as version:
        publishing.publish_version(admin, key=ABOUT, number=1)
    with pytest.raises(DocumentInvalid) as release:
        publishing.rollback(admin, release_id=first.pk)

    assert refusals(version) == refusals(release) == REFUSED
    assert BuilderRelease.objects.count() == 2


def test_a_publish_that_waits_with_it_fails_and_says_why(admin, poster):
    save(admin, "banner@1", 2, text="next")
    schedule = scheduling.schedule_publish(
        admin,
        keys=[ABOUT],
        when=timezone.now() + timedelta(hours=1),
        reviewed=reviewed_now(ABOUT),
    )
    BuilderScheduledPublish.objects.filter(pk=schedule.pk).update(
        scheduled_for=timezone.now() - timedelta(minutes=1),
        versions={
            ABOUT: BuilderVersion.objects.get(document__key=ABOUT, number=1).pk
        },
    )

    assert scheduling.run_due() == {"due": 1, "published": 0}

    schedule.refresh_from_db()
    assert [
        (p["document"], p["path"], p["code"], p["params"])
        for p in schedule.failure
    ] == REFUSED


def test_nothing_is_decided_while_the_storefront_does_not_answer(
    admin, catalogue, poster
):
    catalogue.failure = requests.ConnectionError("down")

    with pytest.raises(StorefrontUnavailableError):
        publishing.publish_version(admin, key=ABOUT, number=1)


def test_a_storefront_that_still_has_it_keeps_the_way_back(
    admin, catalogue, poster
):
    """The storefront that serves decides, not the copy of its blocks here."""
    catalogue.blocks.append(POSTER)
    clear_catalogue_cache()

    assert publishing.publish_version(admin, key=ABOUT, number=1).number == 3


def test_the_stored_upgrade_leaves_it_in_the_history_and_moves_the_rest(
    admin, tenant, catalogue, poster
):
    """Beside a block that has a new version, which is what the run looks at."""
    old = BuilderVersion.objects.get(document__key=ABOUT, number=1)
    mixed = document(("a", section("poster@1")), ("b", section("banner@1")))
    BuilderVersion.objects.filter(pk=old.pk).update(data=mixed)
    banner = next(b for b in catalogue.blocks if b["type"] == "banner")
    banner.update(version=2, accepts=[2], upgrade={"1": []})
    clear_catalogue_cache()
    out = StringIO()

    with mock.patch(
        "core.management.tenant_mixin.tenant_utils.tenant_context",
        lambda _tenant: contextlib.nullcontext(),
    ):
        call_command(
            "persist_block_upgrades",
            "--tenant",
            tenant.schema_name,
            stdout=out,
        )

    assert (
        "template:about version 1: left as it is (the storefront has no poster)"
        in out.getvalue()
    )
    data = dict(
        BuilderVersion.objects.filter(document__key=ABOUT).values_list(
            "number", "data"
        )
    )
    assert data == {1: mixed, 2: document(("a", section("banner@2")))}
