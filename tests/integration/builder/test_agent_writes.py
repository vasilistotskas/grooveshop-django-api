"""What an AI app may do in the page builder, through its staff token.

An AI app reads the pages, the catalogue and the media library
(``admin:builder:read``, any store role). Connected by a store's admin or
owner (``admin:builder:write``) it also edits drafts with its person's
role, checks a publish and shares a short-lived preview; every write is a
version credited to the app, after the person's draft it replaced. It never
publishes, schedules, rolls back or deletes a page
(``403 agent_cannot_publish``) and never changes the media library
(``403 agent_cannot_change_media``).
"""

from __future__ import annotations

import io
import secrets
from datetime import timedelta
from typing import Any
from unittest import mock

import pytest
from allauth.idp.oidc.models import Client, Token
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient

from agent.staff import STAFF_CLIENT_SCOPES, STAFF_SCOPE_PERMISSIONS
from builder import media_services, scheduling, staff_session
from builder.errors import AgentCannotPublish, AssistantIsTheEditors
from builder.models import (
    BuilderDocument,
    BuilderPreviewLink,
    BuilderRelease,
    BuilderScheduledPublish,
    BuilderVersion,
    MediaAsset,
    ScheduleStatus,
)
from builder.services import access, drafts, publishing
from core.utils.i18n import available_language_codes
from tenant.auth_backends import AGENT_CLIENT_ATTR
from tenant.enum import TenantMembershipRole
from tenant.membership import bound_tenant
from tenant.models import TenantDomain
from tenant.staff_actors import agent_client
from tests.integration.builder.conftest import api_as
from tests.utils.builder import document, hero, reviewed_now, section
from tests.utils.openapi import assert_matches_response
from tests.utils.staff import store_staff
from tests.utils.store_settings import switch_store_settings

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("catalogue", "features_on", "staff_ai_access"),
]

HOME = "template:home"
PAGE = "page:about"
DOMAIN = "builder-agent.example"
RESOURCE = f"https://{DOMAIN}/mcp/admin"
EVERY_SCOPE = list(STAFF_SCOPE_PERMISSIONS)
BUILDER_READ = "admin:builder:read"
BUILDER_WRITE = "admin:builder:write"
NO_BUILDER = [
    scope for scope in EVERY_SCOPE if scope not in {BUILDER_READ, BUILDER_WRITE}
]
READ_ONLY = [scope for scope in EVERY_SCOPE if scope != BUILDER_WRITE]


@pytest.fixture(autouse=True)
def domain(tenant):
    TenantDomain.objects.create(tenant=tenant, domain=DOMAIN, is_primary=True)


@pytest.fixture
def staff_ai_access(tenant):
    switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)


@pytest.fixture
def app() -> Client:
    client = Client.objects.create(name="Claude")
    client.set_scopes(list(STAFF_CLIENT_SCOPES))
    client.save()
    return client


def bearer(
    app: Client,
    user,
    scopes: list[str] = EVERY_SCOPE,
    *,
    resource: str = RESOURCE,
) -> APIClient:
    """An API client holding an access token *app* was issued for *user*."""
    raw = secrets.token_urlsafe(32)
    token = Token(
        type=Token.Type.ACCESS_TOKEN,
        client=app,
        user=user,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    token.set_value(raw)
    token.set_scopes(scopes)
    token.set_resources([resource])
    token.save()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
    return client


def save(user, title: str, revision: int, key: str = HOME) -> None:
    drafts.save_draft(
        user,
        key=key,
        draft=document(("a", hero(title))),
        i18n={},
        expected_revision=revision,
    )


def put(
    client: APIClient, title: str, revision: int, *, assistant: bool = False
):
    return client.put(
        reverse("builder:document-draft", kwargs={"key": HOME}),
        {
            "draft": document(("a", hero(title))),
            "i18n": {},
            "assistant": assistant,
        },
        format="json",
        headers={"If-Match": str(revision)},
    )


def editor_session(person) -> APIClient:
    """The editor's own session, opened the way the storefront opens it."""
    token = (
        APIClient()
        .post(
            reverse("builder:staff-session"),
            {"ticket": staff_session.mint_ticket(person)},
            format="json",
        )
        .json()["token"]
    )
    editor = APIClient()
    editor.credentials(HTTP_AUTHORIZATION=f"StaffBearer {token}")
    return editor


def history(person) -> list[dict[str, Any]]:
    return (
        api_as(person)
        .get(reverse("builder:version-list", kwargs={"key": HOME}))
        .json()["results"]
    )


def title_of(number: int) -> str:
    version = BuilderVersion.objects.get(document__key=HOME, number=number)
    return version.data["sections"]["a"]["settings"]["title"]


def draft_title() -> str:
    draft = BuilderDocument.objects.get(key=HOME).draft
    return draft["sections"]["a"]["settings"]["title"]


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


@pytest.fixture
def world(admin) -> dict[str, Any]:
    """A release, a newer draft, a pending schedule and a page."""
    save(admin, "one", 0)
    release = publishing.publish(
        admin, keys=[HOME], reviewed=reviewed_now(HOME)
    ).release
    save(admin, "two", 1)
    schedule = scheduling.schedule_publish(
        admin,
        keys=[HOME],
        reviewed=reviewed_now(HOME),
        when=timezone.now() + timedelta(days=1),
    )
    drafts.save_draft(
        admin,
        key=PAGE,
        draft=document(("b", section("banner@1", {"text": "x"}))),
        i18n={},
        expected_revision=0,
    )
    return {"release": release.pk, "schedule": schedule.pk}


def later() -> str:
    return (timezone.now() + timedelta(days=2)).isoformat()


REFUSED = {
    "publish": lambda w: (
        "post",
        "builder:publish",
        {},
        {"documents": [HOME], "revisions": reviewed_now(HOME)},
    ),
    "publish a version": lambda w: (
        "post",
        "builder:version-publish",
        {"key": HOME, "number": 1},
        {},
    ),
    "rollback": lambda w: (
        "post",
        "builder:rollback",
        {},
        {"release": w["release"]},
    ),
    "delete a page": lambda w: (
        "delete",
        "builder:document-detail",
        {"key": PAGE},
        None,
    ),
    "schedule": lambda w: (
        "post",
        "builder:schedule-list",
        {},
        {
            "documents": [HOME],
            "scheduledFor": later(),
            "revisions": reviewed_now(HOME),
        },
    ),
    "reschedule": lambda w: (
        "patch",
        "builder:schedule-detail",
        {"pk": w["schedule"]},
        {"scheduledFor": later()},
    ),
    "cancel a schedule": lambda w: (
        "delete",
        "builder:schedule-detail",
        {"pk": w["schedule"]},
        None,
    ),
    "acknowledge a schedule": lambda w: (
        "post",
        "builder:schedule-acknowledge",
        {"pk": w["schedule"]},
        None,
    ),
}


def state() -> tuple[Any, ...]:
    schedule = BuilderScheduledPublish.objects.get()
    return (
        BuilderRelease.objects.count(),
        schedule.status,
        schedule.scheduled_for,
        BuilderDocument.objects.filter(key=PAGE).exists(),
        BuilderPreviewLink.objects.count(),
    )


class TestAnAiAppNeverPublishes:
    @pytest.mark.parametrize("call", REFUSED.values(), ids=REFUSED.keys())
    def test_every_way_to_put_work_in_front_of_someone_is_refused(
        self, admin, app, world, call
    ):
        method, name, kwargs, body = call(world)
        before = state()

        response = getattr(bearer(app, admin), method)(
            reverse(name, kwargs=kwargs),
            body,
            format="json",
            headers={"If-Match": "1"},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "agent_cannot_publish"
        assert state() == before
        assert before[1] == ScheduleStatus.PENDING

    def test_the_refusal_comes_before_the_role(self, tenant):
        """Even an owner's AI app: the refusal is not a missing permission."""
        owner = store_staff(tenant, role=TenantMembershipRole.OWNER)
        setattr(owner, AGENT_CLIENT_ATTR, "Claude")

        with pytest.raises(AgentCannotPublish):
            access.require_permission(owner, access.PUBLISH_PERMISSION)
        with pytest.raises(AgentCannotPublish):
            access.require_permission(owner, access.DELETE_PERMISSION)
        access.require_permission(owner, access.CHANGE_PERMISSION)

    def test_presence_stays_open(self, admin, app):
        response = bearer(app, admin).post(
            reverse("builder:presence"), {"documents": [HOME]}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK


class TestWhatTheAppNeeds:
    def test_a_token_without_a_builder_scope_is_forbidden(self, admin, app):
        client = bearer(app, admin, NO_BUILDER)

        assert put(client, "x", 0).status_code == status.HTTP_403_FORBIDDEN
        listed = client.get(reverse("builder:document-list"))
        assert listed.status_code == status.HTTP_403_FORBIDDEN

    def test_the_read_scope_reads_and_never_writes(self, admin, app):
        save(admin, "mine", 0)
        client = bearer(app, admin, READ_ONLY)

        read = client.get(
            reverse("builder:document-detail", kwargs={"key": HOME})
        )

        assert read.status_code == status.HTTP_200_OK
        assert put(client, "x", 1).status_code == status.HTTP_403_FORBIDDEN
        check = client.post(
            reverse("builder:publish-check"),
            {"documents": [HOME]},
            format="json",
        )
        assert check.status_code == status.HTTP_403_FORBIDDEN
        assert draft_title() == "mine"

    def test_a_role_that_may_only_look_reads_and_never_writes(
        self, admin, staff, app
    ):
        save(admin, "mine", 0)
        client = bearer(app, staff)

        listed = client.get(reverse("builder:document-list"))

        assert listed.status_code == status.HTTP_200_OK
        assert put(client, "x", 1).status_code == status.HTTP_403_FORBIDDEN

    def test_without_its_role_permission_the_read_scope_opens_nothing(
        self, staff, app
    ):
        with mock.patch(
            "agent.staff_auth.role_permission_holds", return_value=False
        ):
            listed = bearer(app, staff, READ_ONLY).get(
                reverse("builder:document-list")
            )

        assert listed.status_code == status.HTTP_403_FORBIDDEN

    def test_a_platform_superuser_gets_their_store_role_only(self, tenant, app):
        superuser = store_staff(
            tenant, role=TenantMembershipRole.STAFF, is_superuser=True
        )

        response = put(bearer(app, superuser), "x", 0)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_a_store_that_has_not_turned_it_on_serves_nothing(self, admin, app):
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=False)
        client = bearer(app, admin)

        assert put(client, "x", 0).status_code == status.HTTP_404_NOT_FOUND
        read = client.get(
            reverse("builder:document-detail", kwargs={"key": HOME})
        )
        assert read.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize(
        ("name", "kwargs"),
        [
            ("builder:document-list", {}),
            ("builder:version-list", {"key": HOME}),
            ("builder:release-list", {}),
            ("builder:schedule-list", {}),
            ("builder:preview-link-list", {}),
            ("builder:features", {}),
            ("builder:catalogue", {}),
            ("builder:media-list", {}),
            ("builder:link-search", {}),
            ("builder:link-labels", {}),
        ],
    )
    def test_no_route_answers_an_app_while_it_is_off(
        self, admin, app, name, kwargs
    ):
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=False)

        response = bearer(app, admin).get(reverse(name, kwargs=kwargs))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_a_token_for_another_store_is_refused(self, admin, app):
        client = bearer(app, admin, resource="https://other.example/mcp/admin")

        response = put(client, "x", 0)

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_an_app_that_registered_no_name_is_named_by_its_id(
        self, admin, app
    ):
        Client.objects.filter(pk=app.pk).update(name="")

        put(bearer(app, admin), "x", 0)

        assert history(admin)[0]["agent"] == app.id


class TestPeopleAreUnchanged:
    def test_the_editors_session_publishes_and_is_not_an_app(self, admin):
        editor = editor_session(admin)

        saved = put(editor, "mine", 0)
        published = editor.post(
            reverse("builder:publish"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

        assert saved.status_code == status.HTTP_200_OK
        assert published.status_code == status.HTTP_201_CREATED
        assert [(v["kind"], v["agent"]) for v in history(admin)] == [
            ("publish", None)
        ]

    def test_a_persons_save_makes_no_version(self, admin):
        saved = put(api_as(admin), "mine", 0)

        assert saved.status_code == status.HTTP_200_OK
        assert draft_title() == "mine"
        assert history(admin) == []
        assert agent_client(admin) is None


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


def test_a_token_issued_to_no_app_is_refused(admin):
    raw = secrets.token_urlsafe(32)
    token = Token(
        type=Token.Type.ACCESS_TOKEN,
        client=None,
        user=admin,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    token.set_value(raw)
    token.set_scopes(EVERY_SCOPE)
    token.set_resources([RESOURCE])
    token.save()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")

    assert put(client, "x", 0).status_code == status.HTTP_401_UNAUTHORIZED


class TestAnAppChecksAPublish:
    def test_it_learns_what_a_publish_would_answer_and_nothing_moves(
        self, admin, app, openapi_schema
    ):
        save(admin, "mine", 0)

        response = bearer(app, admin).post(
            reverse("builder:publish-check"),
            {"documents": [HOME]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert (body["ok"], body["changed"]) == (True, [HOME])
        assert not BuilderRelease.objects.exists()
        assert_matches_response(
            openapi_schema, "/api/v1/builder/publish/check", body, "post"
        )

    def test_a_role_that_may_only_look_may_not(self, admin, staff, app):
        save(admin, "mine", 0)

        response = bearer(app, staff).post(
            reverse("builder:publish-check"),
            {"documents": [HOME]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_a_person_still_needs_the_publish_permission(self, admin, staff):
        save(admin, "mine", 0)

        response = api_as(staff).post(
            reverse("builder:publish-check"),
            {"documents": [HOME]},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN


class TestTheCatalogue:
    def test_an_app_reads_what_its_writes_are_held_to(
        self, staff, app, catalogue, openapi_schema, settings
    ):
        settings.BUILDER_MAX_DEPTH = 4

        response = bearer(app, staff, READ_ONLY).get(
            reverse("builder:catalogue")
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["catalogue"]["hash"] == catalogue.hash
        # The storefront's keys travel untouched, as it served them.
        assert body["catalogue"]["blocks"] == catalogue.blocks
        assert body["catalogue"]["documentKinds"] == catalogue.document_kinds
        assert body["limits"] == {
            "maxSectionsPerDocument": settings.BUILDER_MAX_SECTIONS_PER_DOCUMENT,
            "maxBlocksPerNode": settings.BUILDER_MAX_BLOCKS_PER_NODE,
            "maxDepth": 4,
            "maxDocumentBytes": settings.BUILDER_MAX_DOCUMENT_BYTES,
        }
        assert body["languages"] == {
            "base": settings.PARLER_DEFAULT_LANGUAGE_CODE,
            "overlays": sorted(
                available_language_codes()
                - {settings.PARLER_DEFAULT_LANGUAGE_CODE}
            ),
            "served": sorted(bound_tenant().served_locales),
        }
        assert_matches_response(
            openapi_schema, "/api/v1/builder/catalogue", body
        )

    @pytest.mark.parametrize(
        ("available", "served"),
        [([], ["el"]), (["en", "el"], ["el", "en"])],
        ids=["the default alone", "every language it lists"],
    )
    def test_the_languages_a_text_needs_are_the_ones_the_store_serves(
        self, admin, catalogue, monkeypatch, available, served
    ):
        # A store that lists no languages serves its default alone: an
        # app writing its page owes no other language, though the platform
        # has more (`overlays`).
        store = bound_tenant()
        monkeypatch.setattr(store, "default_locale", "el")
        monkeypatch.setattr(store, "available_locales", available)

        languages = (
            api_as(admin).get(reverse("builder:catalogue")).json()["languages"]
        )

        assert languages["served"] == served

    def test_a_block_whose_feature_is_off_is_left_out(
        self, admin, catalogue, features_on
    ):
        features_on.side_effect = lambda name: name != "newsletter"

        blocks = (
            api_as(admin)
            .get(reverse("builder:catalogue"))
            .json()["catalogue"]["blocks"]
        )

        types = [block["type"] for block in blocks]
        assert "newsletter" not in types
        assert len(types) == len(catalogue.blocks) - 1

    def test_a_block_naming_a_feature_unknown_here_is_left_out(
        self, admin, catalogue, features_on
    ):
        def features(name: str) -> bool:
            if name == "newsletter":
                raise KeyError(name)
            return True

        features_on.side_effect = features

        blocks = (
            api_as(admin)
            .get(reverse("builder:catalogue"))
            .json()["catalogue"]["blocks"]
        )

        assert blocks == [
            block for block in catalogue.blocks if block["type"] != "newsletter"
        ]

    def test_no_storefront_is_a_503(self, admin, catalogue):
        catalogue.status = 500

        response = api_as(admin).get(reverse("builder:catalogue"))

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "storefront_unavailable"


def png(name: str = "red.png") -> SimpleUploadedFile:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 20), "red").save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), "image/png")


@pytest.fixture
def asset(admin) -> MediaAsset:
    return media_services.create_asset(admin, upload=png()).asset


class TestTheMediaLibrary:
    def test_an_app_reads_it_with_the_read_scope(
        self, staff, app, asset, openapi_schema
    ):
        client = bearer(app, staff, READ_ONLY)

        listed = client.get(reverse("builder:media-list"))
        one = client.get(
            reverse("builder:media-detail", kwargs={"pk": asset.pk})
        )

        assert listed.status_code == status.HTTP_200_OK
        assert [item["id"] for item in listed.json()["results"]] == [asset.pk]
        assert one.status_code == status.HTTP_200_OK
        assert_matches_response(
            openapi_schema, "/api/v1/builder/media/{id}", one.json()
        )

    @pytest.mark.parametrize(
        "call",
        [
            lambda pk: ("post", "builder:media-list", {}, {"file": png()}),
            lambda pk: (
                "post",
                "builder:media-import",
                {},
                {"url": "/img/red.png"},
            ),
            lambda pk: (
                "patch",
                "builder:media-detail",
                {"pk": pk},
                {"focalX": 0.1},
            ),
            lambda pk: ("delete", "builder:media-detail", {"pk": pk}, None),
        ],
        ids=["upload", "import", "change", "delete"],
    )
    def test_every_change_is_refused_even_to_an_owners_app(
        self, tenant, app, asset, call
    ):
        owner = store_staff(tenant, role=TenantMembershipRole.OWNER)
        method, name, kwargs, body = call(asset.pk)

        response = getattr(bearer(app, owner), method)(
            reverse(name, kwargs=kwargs),
            body,
            format="multipart" if name == "builder:media-list" else "json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "agent_cannot_change_media"
        asset.refresh_from_db()
        assert (MediaAsset.objects.count(), asset.focal_x) == (1, 0.5)

    def test_a_person_still_changes_it(self, admin, asset):
        response = api_as(admin).patch(
            reverse("builder:media-detail", kwargs={"pk": asset.pk}),
            {"focalX": 0.1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK


class TestAnAppSharesAPreview:
    def test_its_link_is_short_lived_credited_and_listed(
        self, admin, app, openapi_schema, settings
    ):
        settings.BUILDER_AGENT_PREVIEW_LINK_TTL_SECONDS = 600
        save(admin, "mine", 0)
        before = timezone.now()

        response = bearer(app, admin).post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["agent"] == "Claude"
        link = BuilderPreviewLink.objects.get()
        assert (link.agent, link.created_by_staff_id) == ("Claude", admin.pk)
        assert (
            before + timedelta(seconds=600)
            <= link.expires_at
            <= timezone.now() + timedelta(seconds=600)
        )
        listed = api_as(admin).get(reverse("builder:preview-link-list")).json()
        assert [
            (item["agent"], item["createdBy"]["id"]) for item in listed
        ] == [("Claude", admin.pk)]
        assert_matches_response(
            openapi_schema, "/api/v1/builder/preview-links", listed
        )

    def test_a_persons_link_names_no_app(self, admin):
        save(admin, "mine", 0)

        response = api_as(admin).post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

        assert response.json()["agent"] is None
        assert BuilderPreviewLink.objects.get().agent == ""


class TestAnAppsPreviewLinks:
    def _share(self, client: APIClient):
        return client.post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

    def test_an_app_ends_only_its_own_links(self, admin, app):
        save(admin, "mine", 0)
        persons = api_as(admin).post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )
        assert persons.status_code == status.HTTP_201_CREATED
        client = bearer(app, admin)
        own = self._share(client)
        assert own.status_code == status.HTTP_201_CREATED

        theirs = client.delete(
            reverse(
                "builder:preview-link-detail",
                kwargs={"pk": persons.json()["id"]},
            )
        )
        mine = client.delete(
            reverse(
                "builder:preview-link-detail", kwargs={"pk": own.json()["id"]}
            )
        )

        assert theirs.status_code == status.HTTP_404_NOT_FOUND
        assert mine.status_code == status.HTTP_204_NO_CONTENT

    def test_a_renamed_app_still_ends_its_own_links(self, admin, app):
        save(admin, "mine", 0)
        own = self._share(bearer(app, admin))
        assert own.status_code == status.HTTP_201_CREATED
        app.name = "Claude for Work"
        app.save()

        ended = bearer(app, admin).delete(
            reverse(
                "builder:preview-link-detail", kwargs={"pk": own.json()["id"]}
            )
        )

        assert ended.status_code == status.HTTP_204_NO_CONTENT

    def test_another_app_with_the_same_name_cannot_end_them(self, admin, app):
        save(admin, "mine", 0)
        own = self._share(bearer(app, admin))
        assert own.status_code == status.HTTP_201_CREATED
        namesake = Client.objects.create(name=app.name)
        namesake.set_scopes(list(STAFF_CLIENT_SCOPES))
        namesake.save()

        refused = bearer(namesake, admin).delete(
            reverse(
                "builder:preview-link-detail", kwargs={"pk": own.json()["id"]}
            )
        )

        assert refused.status_code == status.HTTP_404_NOT_FOUND
        assert BuilderPreviewLink.objects.filter(pk=own.json()["id"]).exists()

    def test_apps_have_a_limit_of_their_own(self, admin, app, settings):
        settings.BUILDER_MAX_AGENT_PREVIEW_LINKS = 1
        save(admin, "mine", 0)
        client = bearer(app, admin)
        assert self._share(client).status_code == status.HTTP_201_CREATED

        refused = self._share(client)
        person = api_as(admin).post(
            reverse("builder:preview-link-list"),
            {"documents": [HOME], "revisions": reviewed_now(HOME)},
            format="json",
        )

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert person.status_code == status.HTTP_201_CREATED


def test_the_schema_names_every_credential_a_builder_route_takes(
    openapi_schema,
):
    """A person signs in with a session or a ``StaffBearer`` token, an
    AI app with its OAuth bearer token: the schema lists all three on the
    builder's staff routes."""
    operation = openapi_schema["paths"]["/api/v1/builder/catalogue"]["get"]

    assert {name for entry in operation["security"] for name in entry} == {
        "cookieAuth",
        "staffAgentAuth",
        "staffTokenAuth",
        "tokenAuth",
    }
