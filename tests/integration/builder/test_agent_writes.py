"""What an AI app may do in the page builder, through its staff token.

An AI app connected by a store's admin or owner (``admin:builder:write``)
edits drafts with its person's role; every write is a version credited to
the app, after the person's draft it replaced, and it never publishes,
schedules, rolls back, deletes a page or shares a draft
(``403 agent_cannot_publish``).
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

import pytest
from allauth.idp.oidc.models import Client, Token
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from agent.staff import STAFF_CLIENT_SCOPES, STAFF_SCOPE_PERMISSIONS
from builder import scheduling, services, staff_session
from builder.errors import AgentCannotPublish
from builder.models import (
    BuilderDocument,
    BuilderPreviewLink,
    BuilderRelease,
    BuilderScheduledPublish,
    BuilderVersion,
    ScheduleStatus,
)
from tenant.auth_backends import AGENT_CLIENT_ATTR
from tenant.enum import TenantMembershipRole
from tenant.models import TenantDomain
from tenant.staff_actors import agent_client
from tests.integration.builder.conftest import api_as
from tests.utils.builder import document, hero, section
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
READ_ONLY = [scope for scope in EVERY_SCOPE if scope != "admin:builder:write"]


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
    services.save_draft(
        user,
        key=key,
        draft=document(("a", hero(title))),
        i18n={},
        expected_revision=revision,
    )


def put(client: APIClient, title: str, revision: int):
    return client.put(
        reverse("builder:document-draft", kwargs={"key": HOME}),
        {"draft": document(("a", hero(title))), "i18n": {}},
        format="json",
        headers={"If-Match": str(revision)},
    )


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
        services.create_checkpoint(admin, key=HOME)

        put(bearer(app, admin), "from the app", 1)

        assert [(v["number"], v["agent"]) for v in history(admin)] == [
            (2, "Claude"),
            (1, None),
        ]

    def test_a_restore_keeps_the_draft_it_replaces(self, admin, app):
        save(admin, "one", 0)
        services.create_checkpoint(admin, key=HOME)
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
        services.publish(admin, keys=[HOME])
        save(admin, "two", 1)

        response = bearer(app, admin).post(
            reverse("builder:document-discard", kwargs={"key": HOME}),
            headers={"If-Match": "2"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert [
            (v["number"], v["kind"], v["agent"]) for v in history(admin)
        ] == [
            (2, "checkpoint", None),
            (1, "publish", None),
        ]
        assert (title_of(2), draft_title()) == ("two", "one")


@pytest.fixture
def world(admin) -> dict[str, Any]:
    """A release, a newer draft, a pending schedule and a page."""
    save(admin, "one", 0)
    release = services.publish(admin, keys=[HOME]).release
    save(admin, "two", 1)
    schedule = scheduling.schedule_publish(
        admin, keys=[HOME], when=timezone.now() + timedelta(days=1)
    )
    services.save_draft(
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
    "publish": lambda w: ("post", "builder:publish", {}, {"documents": [HOME]}),
    "publish check": lambda w: (
        "post",
        "builder:publish-check",
        {},
        {"documents": [HOME]},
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
        {"documents": [HOME], "scheduledFor": later()},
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
    "share a preview link": lambda w: (
        "post",
        "builder:preview-link-list",
        {},
        {"documents": [HOME]},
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
            services.require_permission(owner, services.PUBLISH_PERMISSION)
        with pytest.raises(AgentCannotPublish):
            services.require_permission(owner, services.DELETE_PERMISSION)
        services.require_permission(owner, services.CHANGE_PERMISSION)

    def test_presence_stays_open(self, admin, app):
        response = bearer(app, admin).post(
            reverse("builder:presence"), {"documents": [HOME]}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK


class TestWhatTheAppNeeds:
    def test_a_token_without_the_scope_is_forbidden(self, admin, app):
        client = bearer(app, admin, READ_ONLY)

        assert put(client, "x", 0).status_code == status.HTTP_403_FORBIDDEN
        listed = client.get(reverse("builder:document-list"))
        assert listed.status_code == status.HTTP_403_FORBIDDEN

    def test_a_role_that_may_only_look_is_forbidden(self, staff, app):
        assert (
            put(bearer(app, staff), "x", 0).status_code
            == status.HTTP_403_FORBIDDEN
        )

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
        token = (
            APIClient()
            .post(
                reverse("builder:staff-session"),
                {"ticket": staff_session.mint_ticket(admin)},
                format="json",
            )
            .json()["token"]
        )
        editor = APIClient()
        editor.credentials(HTTP_AUTHORIZATION=f"StaffBearer {token}")

        saved = put(editor, "mine", 0)
        published = editor.post(
            reverse("builder:publish"), {"documents": [HOME]}, format="json"
        )

        assert saved.status_code == status.HTTP_200_OK
        assert published.status_code == status.HTTP_201_CREATED
        assert [(v["kind"], v["agent"]) for v in history(admin)] == [
            ("publish", None)
        ]

    def test_a_persons_save_makes_no_version(self, admin):
        put(api_as(admin), "mine", 0)

        assert history(admin) == []
        assert agent_client(admin) is None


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
