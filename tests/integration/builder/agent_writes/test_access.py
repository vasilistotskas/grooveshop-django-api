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

import secrets
from datetime import timedelta
from typing import Any
from unittest import mock

import pytest
from allauth.idp.oidc.models import Client, Token
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from builder import scheduling
from builder.errors import AgentCannotPublish
from builder.models import (
    BuilderDocument,
    BuilderPreviewLink,
    BuilderRelease,
    BuilderScheduledPublish,
    ScheduleStatus,
)
from builder.services import access, drafts, publishing
from tenant.auth_backends import AGENT_CLIENT_ATTR
from tenant.enum import TenantMembershipRole
from tenant.staff_actors import agent_client
from tests.integration.builder.agent_writes.support import (
    EVERY_SCOPE,
    HOME,
    NO_BUILDER,
    PAGE,
    READ_ONLY,
    RESOURCE,
    bearer,
    draft_title,
    editor_session,
    history,
    put,
    save,
)
from tests.integration.builder.conftest import api_as
from tests.utils.builder import document, reviewed_now, section
from tests.utils.openapi import assert_matches_response
from tests.utils.staff import store_staff
from tests.utils.store_settings import switch_store_settings

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("catalogue", "features_on", "staff_ai_access"),
]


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
