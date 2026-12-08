"""Publishing, scheduling and sharing name the revisions their person
reviewed (#856): a draft that moved since (an AI app's save between the
person's last look and their click) is refused, never released or shared
in their name."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from builder import preview_links
from builder.models import (
    BuilderDocument,
    BuilderPreviewLink,
    BuilderRelease,
    BuilderScheduledPublish,
)
from builder.services import drafts
from tests.integration.builder.conftest import api_as
from tests.utils.builder import document, hero
from tests.utils.sql_locks import document_lock_statements, in_key_order

pytestmark = pytest.mark.django_db

HOME = "template:home"


def save(user, title: str, key: str = HOME) -> int:
    revision = (
        BuilderDocument.objects.filter(key=key)
        .values_list("draft_revision", flat=True)
        .first()
        or 0
    )
    return drafts.save_draft(
        user,
        key=key,
        draft=document(("a", hero(title))),
        i18n={},
        expected_revision=revision,
    ).draft_revision


@pytest.fixture
def client(admin, catalogue, features_on):
    return api_as(admin)


def publish(client, revisions: dict[str, int], *keys: str):
    return client.post(
        reverse("builder:publish"),
        {"documents": list(keys or revisions), "revisions": revisions},
        format="json",
    )


def share(client, revisions: dict[str, int]):
    return client.post(
        reverse("builder:preview-link-list"),
        {"documents": list(revisions), "revisions": revisions},
        format="json",
    )


def schedule(client, revisions: dict[str, int]):
    return client.post(
        reverse("builder:schedule-list"),
        {
            "documents": list(revisions),
            "revisions": revisions,
            "scheduledFor": (timezone.now() + timedelta(days=2)).isoformat(),
        },
        format="json",
    )


ROUTES = [
    pytest.param(publish, BuilderRelease, id="publish"),
    pytest.param(share, BuilderPreviewLink, id="share"),
    pytest.param(schedule, BuilderScheduledPublish, id="schedule"),
]


@pytest.mark.parametrize(("send", "made"), ROUTES)
class TestTheRevisionsReviewed:
    def test_the_drafts_reviewed_go_ahead(self, client, admin, send, made):
        revision = save(admin, "mine")

        response = send(client, {HOME: revision})

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert made.objects.count() == 1

    def test_a_draft_that_moved_since_is_refused_with_who_moved_it(
        self, client, admin, send, made
    ):
        reviewed = save(admin, "mine")
        moved = save(admin, "an AI app's edit")

        response = send(client, {HOME: reviewed})

        assert response.status_code == status.HTTP_409_CONFLICT
        body = response.json()
        assert (body["code"], body["currentRevision"]) == (
            "revision_conflict",
            moved,
        )
        assert body["updatedBy"]["id"] == admin.pk
        assert not made.objects.exists()

    def test_revisions_must_name_exactly_the_documents(
        self, client, admin, send, made
    ):
        revision = save(admin, "mine")

        response = client.post(
            *_request(send, [HOME], {HOME: revision, "page:other": 1}),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert [e["code"] for e in response.json()["errors"]] == [
            "revisions_mismatch"
        ]
        assert not made.objects.exists()

    def test_a_document_key_with_a_digit_is_read_as_written(
        self, client, admin, send, made
    ):
        key = "page:sale2026"
        revision = drafts.save_draft(
            admin,
            key=key,
            draft={"sections": {}, "order": []},
            i18n={},
            expected_revision=0,
        ).draft_revision

        response = send(client, {key: revision})

        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_a_call_without_revisions_is_refused(
        self, client, admin, send, made
    ):
        save(admin, "mine")

        response = client.post(*_request(send, [HOME], None), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert list(response.json()["fields"]) == ["revisions"]
        assert not made.objects.exists()


def _request(send, documents: list[str], revisions: dict[str, int] | None):
    """The route and body *send* posts, with *documents* and *revisions*
    set apart (``None`` leaves ``revisions`` out)."""
    body: dict = {"documents": documents}
    if revisions is not None:
        body["revisions"] = revisions
    if send is publish:
        return reverse("builder:publish"), body
    if send is share:
        return reverse("builder:preview-link-list"), body
    body["scheduledFor"] = (timezone.now() + timedelta(days=2)).isoformat()
    return reverse("builder:schedule-list"), body


def test_a_share_checks_and_freezes_its_drafts_under_their_row_locks(
    admin, catalogue, features_on
):
    revision = save(admin, "mine")

    with CaptureQueriesContext(connection) as queries:
        preview_links.create(admin, keys=[HOME], reviewed={HOME: revision})

    locks = document_lock_statements(queries.captured_queries)
    assert len(locks) == 1
    assert in_key_order(locks[0])
