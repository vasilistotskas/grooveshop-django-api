"""The versions an AI app's writes make: whom each is credited to and how
long they are kept.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework import status

from builder.errors import AssistantIsTheEditors
from builder.models import (
    BuilderDocument,
    BuilderVersion,
)
from builder.services import drafts, publishing
from tests.integration.builder.agent_writes.support import (
    HOME,
    bearer,
    draft_title,
    editor_session,
    history,
    put,
    save,
    title_of,
)
from tests.utils.builder import reviewed_now
from tests.utils.openapi import assert_matches_response

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("catalogue", "features_on", "staff_ai_access"),
]


class TestAnAiWriteIsCreditedToTheApp:
    def test_a_save_is_a_version_after_the_persons_draft(
        self, admin, app, openapi_schema
    ):
        save(admin, "mine", 0)

        response = put(bearer(app, admin), "from the app", 1)

        assert response.status_code == status.HTTP_200_OK
        listed = history(admin)
        assert [
            (v["number"], v["kind"], v["agent"], v["createdBy"]["id"])
            for v in listed
        ] == [
            (2, "checkpoint", "Claude", admin.pk),
            (1, "checkpoint", None, admin.pk),
        ]
        assert (title_of(1), title_of(2)) == ("mine", "from the app")
        assert_matches_response(
            openapi_schema,
            "/api/v1/builder/documents/{key}/versions",
            {"count": 2, "next": None, "previous": None, "results": listed},
        )

    def test_the_same_content_again_adds_nothing(self, admin, app):
        client = bearer(app, admin)
        put(client, "from the app", 0)

        again = put(client, "from the app", 1)

        assert again.status_code == status.HTTP_200_OK
        assert again.json()["draftRevision"] == 1
        assert [(v["number"], v["agent"]) for v in history(admin)] == [
            (1, "Claude")
        ]

    def test_a_draft_a_version_holds_is_not_frozen_twice(self, admin, app):
        save(admin, "mine", 0)
        drafts.create_checkpoint(admin, key=HOME)

        put(bearer(app, admin), "from the app", 1)

        assert [(v["number"], v["agent"]) for v in history(admin)] == [
            (2, "Claude"),
            (1, None),
        ]

    def test_a_restore_keeps_the_draft_it_replaces(self, admin, app):
        save(admin, "one", 0)
        drafts.create_checkpoint(admin, key=HOME)
        save(admin, "two", 1)

        response = bearer(app, admin).post(
            reverse(
                "builder:version-restore", kwargs={"key": HOME, "number": 1}
            ),
            headers={"If-Match": "2"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert [
            (v["number"], v["kind"], v["agent"], v["restoredFrom"])
            for v in history(admin)
        ] == [
            (3, "restore", "Claude", 1),
            (2, "checkpoint", None, None),
            (1, "checkpoint", None, None),
        ]
        assert (title_of(2), draft_title()) == ("two", "one")

    def test_a_discard_keeps_the_draft_it_throws_away(self, admin, app):
        save(admin, "one", 0)
        publishing.publish(admin, keys=[HOME], reviewed=reviewed_now(HOME))
        save(admin, "two", 1)

        response = bearer(app, admin).post(
            reverse("builder:document-discard", kwargs={"key": HOME}),
            headers={"If-Match": "2"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert [
            (v["number"], v["kind"], v["agent"], v["restoredFrom"])
            for v in history(admin)
        ] == [
            (3, "restore", "Claude", 1),
            (2, "checkpoint", None, None),
            (1, "publish", None, None),
        ]
        assert (title_of(2), draft_title()) == ("two", "one")

    def test_an_apps_save_and_discard_freeze_nothing_in_the_persons_name(
        self, admin, app
    ):
        save(admin, "one", 0)
        publishing.publish(admin, keys=[HOME], reviewed=reviewed_now(HOME))
        client = bearer(app, admin)
        for step in range(3):
            revision = BuilderDocument.objects.get(key=HOME).draft_revision
            assert put(client, f"ai {step}", revision).status_code == 200
            discarded = client.post(
                reverse("builder:document-discard", kwargs={"key": HOME}),
                headers={"If-Match": str(revision + 1)},
            )
            assert discarded.status_code == status.HTTP_200_OK

        persons = BuilderVersion.objects.filter(
            document__key=HOME, agent=""
        ).exclude(kind="publish")
        assert list(persons) == []
        assert draft_title() == "one"

    def test_a_discard_of_a_page_never_published_records_the_empty_draft(
        self, admin, app
    ):
        save(admin, "mine", 0)

        response = bearer(app, admin).post(
            reverse("builder:document-discard", kwargs={"key": HOME}),
            headers={"If-Match": "1"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert [
            (v["number"], v["kind"], v["agent"]) for v in history(admin)
        ] == [
            (2, "checkpoint", "Claude"),
            (1, "checkpoint", None),
        ]
        assert title_of(1) == "mine"


class TestAChangeKeptFromTheEditorsAssistant:
    """The person keeps a change the editor's assistant proposed: their save
    says so, and the history credits it like an AI app's write."""

    def test_it_is_a_version_after_the_persons_draft(
        self, admin, openapi_schema
    ):
        editor = editor_session(admin)
        put(editor, "mine", 0)

        kept = put(editor, "kept from the assistant", 1, assistant=True)

        assert kept.status_code == status.HTTP_200_OK
        listed = history(admin)
        assert [
            (v["number"], v["agent"], v["assistant"], v["createdBy"]["id"])
            for v in listed
        ] == [(2, None, True, admin.pk), (1, None, False, admin.pk)]
        assert (title_of(1), title_of(2)) == (
            "mine",
            "kept from the assistant",
        )
        assert_matches_response(
            openapi_schema,
            "/api/v1/builder/documents/{key}/versions",
            {"count": 2, "next": None, "previous": None, "results": listed},
        )

    def test_the_persons_role_still_decides(self, staff):
        response = put(editor_session(staff), "kept", 0, assistant=True)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not BuilderVersion.objects.exists()

    def test_an_app_may_not_say_it(self, admin, app):
        response = put(bearer(app, admin), "from the app", 0, assistant=True)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == AssistantIsTheEditors.default_code
        assert not BuilderDocument.objects.exists()

    def test_keeps_are_pruned_with_the_ais_versions(self, admin, settings):
        settings.BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT = 2
        editor = editor_session(admin)
        put(editor, "mine", 0)
        for step in range(4):
            revision = BuilderDocument.objects.get(key=HOME).draft_revision
            kept = put(editor, f"kept {step}", revision, assistant=True)
            assert kept.status_code == status.HTTP_200_OK

        versions = BuilderVersion.objects.filter(document__key=HOME)
        assert versions.filter(assistant=True).count() == 2
        assert [
            title_of(number)
            for number in versions.filter(assistant=False).values_list(
                "number", flat=True
            )
        ] == ["mine"]


class TestAnAppsVersionsArePrunedApart:
    def test_many_app_edits_keep_the_persons_frozen_draft(
        self, admin, app, settings
    ):
        settings.BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT = 2
        save(admin, "mine", 0)
        client = bearer(app, admin)
        for step in range(5):
            revision = BuilderDocument.objects.get(key=HOME).draft_revision
            assert put(client, f"ai {step}", revision).status_code == 200

        versions = BuilderVersion.objects.filter(document__key=HOME)
        assert versions.exclude(agent="").count() == 2
        assert [
            title_of(number)
            for number in versions.filter(agent="").values_list(
                "number", flat=True
            )
        ] == ["mine"]
