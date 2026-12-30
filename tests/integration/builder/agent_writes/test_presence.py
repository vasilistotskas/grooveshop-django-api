"""AI app presence, document saver and conflict attribution."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from allauth.idp.oidc.models import Client
from django.core.cache import cache
from django.db import transaction
from django.urls import reverse
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework import status

from agent.staff import STAFF_CLIENT_SCOPES
from builder.presence import _agent_member, _app_key, _apps_key
from tests.integration.builder.agent_writes.support import (
    HOME,
    PAGE,
    bearer,
    put,
    save,
)
from tests.integration.builder.conftest import api_as

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("catalogue", "features_on", "staff_ai_access"),
]


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


def _beat(client, *documents):
    return client.post(
        reverse("builder:presence"),
        {"documents": list(documents)},
        format="json",
    )


def _display_name(user) -> str:
    return user.get_full_name().strip() or user.get_username()


class TestAgentPresence:
    def test_app_save_lists_callers_own_app_with_exact_shape(
        self, admin, staff, app, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            saved = put(bearer(app, admin), "ai edit", 0)
        assert saved.status_code == status.HTTP_200_OK

        seen_by_admin = _beat(api_as(admin), HOME, PAGE)
        assert seen_by_admin.status_code == status.HTTP_200_OK
        (entry,) = seen_by_admin.json()["documents"][HOME]
        assert seen_by_admin.json() == {
            "documents": {
                HOME: [
                    {
                        "id": admin.pk,
                        "name": _display_name(admin),
                        "since": entry["since"],
                        "agent": "Claude",
                    }
                ],
                PAGE: [],
            }
        }
        assert entry["since"]

        seen_by_staff = _beat(api_as(staff), HOME).json()["documents"][HOME]
        assert [(e["id"], e["agent"]) for e in seen_by_staff] == [
            (admin.pk, "Claude"),
            (admin.pk, None),
        ]

    def test_persons_open_documents_stay_when_their_app_writes(
        self, admin, staff, app, django_capture_on_commit_callbacks
    ):
        admin_client, staff_client = api_as(admin), api_as(staff)
        assert _beat(admin_client, HOME, PAGE).status_code == status.HTTP_200_OK

        with django_capture_on_commit_callbacks(execute=True):
            assert put(bearer(app, admin), "ai edit", 0).status_code == (
                status.HTTP_200_OK
            )

        seen = _beat(staff_client, HOME, PAGE).json()["documents"]
        assert {(e["id"], e["agent"]) for e in seen[HOME]} == {
            (admin.pk, None),
            (admin.pk, "Claude"),
        }
        assert [(e["id"], e["agent"]) for e in seen[PAGE]] == [(admin.pk, None)]

        # Moving or signing out clears only the person's own record, never the
        # AI app's.
        assert _beat(admin_client, PAGE).status_code == status.HTTP_200_OK
        assert [
            (e["id"], e["agent"])
            for e in _beat(staff_client, HOME).json()["documents"][HOME]
        ] == [(admin.pk, "Claude")]

        assert (
            admin_client.delete(reverse("builder:presence")).status_code
            == status.HTTP_204_NO_CONTENT
        )
        assert [
            (e["id"], e["agent"])
            for e in _beat(staff_client, HOME).json()["documents"][HOME]
        ] == [(admin.pk, "Claude")]

    def test_app_presence_lapses_and_person_heartbeat_keeps_set_alive(
        self, admin, app, settings, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            assert put(bearer(app, admin), "ai edit", 0).status_code == (
                status.HTTP_200_OK
            )

        member = _agent_member(admin.pk, "Claude")
        app_redis_key = cache.make_and_validate_key(_app_key(HOME, member))
        ttl = cache._cache.get_client(app_redis_key).ttl(app_redis_key)
        assert 0 < ttl <= settings.BUILDER_AGENT_PRESENCE_TTL_SECONDS

        # A person's shorter heartbeat must not shorten the app's set below
        # the agent's own TTL.
        assert _beat(api_as(admin), HOME).status_code == status.HTTP_200_OK
        apps_redis_key = cache.make_and_validate_key(_apps_key(HOME))
        set_ttl = cache._cache.get_client(apps_redis_key).ttl(apps_redis_key)
        assert set_ttl > settings.BUILDER_AGENT_PRESENCE_TTL_SECONDS

        cache.touch(_app_key(HOME, member), 0)
        assert _beat(api_as(admin), HOME).json()["documents"][HOME] == []

    def test_person_keys_and_record_match_origin_main_and_stay_apart_from_apps(
        self, admin, staff, app, django_capture_on_commit_callbacks
    ):
        assert _beat(api_as(admin), HOME).status_code == status.HTTP_200_OK
        with django_capture_on_commit_callbacks(execute=True):
            assert put(bearer(app, admin), "ai edit", 0).status_code == (
                status.HTTP_200_OK
            )

        seen_by_staff = _beat(api_as(staff), HOME).json()["documents"][HOME]
        person_entry = next(
            e
            for e in seen_by_staff
            if e["id"] == admin.pk and e["agent"] is None
        )
        app_entry = next(
            e
            for e in seen_by_staff
            if e["id"] == admin.pk and e["agent"] == "Claude"
        )

        # Person keys and record shape are byte for byte what origin/main
        # writes: integer-string staff ids in the set, {name, since} in the
        # record, and no app members mixed in.
        assert cache.set_members(f"builder:presence:on:{HOME}") == {
            str(admin.pk),
            str(staff.pk),
        }
        assert cache.set_members(f"builder:presence:open:{admin.pk}") == {HOME}
        assert cache.get(f"builder:presence:who:{HOME}:{admin.pk}") == {
            "name": _display_name(admin),
            "since": person_entry["since"],
        }

        # Apps live in their own set and record keys.
        member = _agent_member(admin.pk, "Claude")
        assert cache.set_members(f"builder:presence:apps:{HOME}") == {member}
        assert cache.get(f"builder:presence:app:{HOME}:{member}") == {
            "id": admin.pk,
            "name": _display_name(admin),
            "since": app_entry["since"],
            "agent": "Claude",
        }

    def test_repeated_app_writes_keep_since_and_two_apps_stay_apart(
        self, admin, app, django_capture_on_commit_callbacks
    ):
        second_app = Client.objects.create(name="ChatGPT")
        second_app.set_scopes(list(STAFF_CLIENT_SCOPES))
        second_app.save()

        with django_capture_on_commit_callbacks(execute=True):
            assert put(bearer(app, admin), "one", 0).status_code == (
                status.HTTP_200_OK
            )
        first_since = _beat(api_as(admin), HOME).json()["documents"][HOME][0][
            "since"
        ]

        with django_capture_on_commit_callbacks(execute=True):
            assert put(bearer(app, admin), "two", 1).status_code == (
                status.HTTP_200_OK
            )
        second_since = _beat(api_as(admin), HOME).json()["documents"][HOME][0][
            "since"
        ]
        assert second_since == first_since

        with django_capture_on_commit_callbacks(execute=True):
            assert put(bearer(second_app, admin), "three", 2).status_code == (
                status.HTTP_200_OK
            )
        entries = _beat(api_as(admin), HOME).json()["documents"][HOME]
        assert {(e["id"], e["agent"]) for e in entries} == {
            (admin.pk, "Claude"),
            (admin.pk, "ChatGPT"),
        }

    def test_restore_and_discard_record_agent_presence(
        self, admin, app, django_capture_on_commit_callbacks
    ):
        save(admin, "one", 0)
        client = bearer(app, admin)
        with django_capture_on_commit_callbacks(execute=True):
            assert put(client, "two", 1).status_code == status.HTTP_200_OK

        cache.clear()
        with django_capture_on_commit_callbacks(execute=True):
            restored = client.post(
                reverse(
                    "builder:version-restore", kwargs={"key": HOME, "number": 1}
                ),
                headers={"If-Match": "2"},
            )
        assert restored.status_code == status.HTTP_200_OK
        assert [
            e["agent"]
            for e in _beat(api_as(admin), HOME).json()["documents"][HOME]
        ] == ["Claude"]

        cache.clear()
        with django_capture_on_commit_callbacks(execute=True):
            discarded = client.post(
                reverse("builder:document-discard", kwargs={"key": HOME}),
                headers={"If-Match": "3"},
            )
        assert discarded.status_code == status.HTTP_200_OK
        assert [
            e["agent"]
            for e in _beat(api_as(admin), HOME).json()["documents"][HOME]
        ] == ["Claude"]

    def test_refused_app_writes_record_nothing(
        self, admin, app, django_capture_on_commit_callbacks
    ):
        save(admin, "one", 0)
        client = bearer(app, admin)

        # 409 revision conflict
        with django_capture_on_commit_callbacks(execute=True):
            conflict = put(client, "stale", 0)
        assert conflict.status_code == status.HTTP_409_CONFLICT
        assert _beat(api_as(admin), HOME).json()["documents"][HOME] == []

        # 400 validation error
        with django_capture_on_commit_callbacks(execute=True):
            invalid = client.put(
                reverse("builder:document-draft", kwargs={"key": HOME}),
                {
                    "draft": {
                        "sections": {"a": {"type": "nope"}},
                        "order": ["a"],
                    }
                },
                format="json",
                headers={"If-Match": "1"},
            )
        assert invalid.status_code == status.HTTP_400_BAD_REQUEST
        assert _beat(api_as(admin), HOME).json()["documents"][HOME] == []

    def test_cache_failure_never_fails_the_save(
        self, admin, app, django_capture_on_commit_callbacks
    ):
        with (
            patch(
                "builder.presence.cache.add_to_set",
                side_effect=RedisConnectionError("redis down"),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = put(bearer(app, admin), "ai edit", 0)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["draftRevision"] == 1
        assert response.json()["agent"] == "Claude"

    @pytest.mark.django_db(transaction=True)
    def test_rolled_back_app_save_records_no_presence(self, admin, app):
        class _Abort(Exception):
            pass

        client = bearer(app, admin)
        with pytest.raises(_Abort):
            with transaction.atomic():
                assert put(client, "ai edit", 0).status_code == (
                    status.HTTP_200_OK
                )
                raise _Abort()

        assert _beat(api_as(admin), HOME).json()["documents"][HOME] == []

    def test_unchanged_app_save_records_no_presence_and_keeps_saver(
        self, admin, app, django_capture_on_commit_callbacks
    ):
        save(admin, "unchanged", 0)

        with django_capture_on_commit_callbacks(execute=True):
            response = put(bearer(app, admin), "unchanged", 1)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["draftRevision"] == 1
        assert response.json()["agent"] is None
        assert _beat(api_as(admin), HOME).json()["documents"][HOME] == []

    def test_app_presence_calls_do_not_touch_persons_open_documents(
        self, admin, staff, app
    ):
        assert _beat(api_as(admin), HOME, PAGE).status_code == (
            status.HTTP_200_OK
        )
        client = bearer(app, admin)
        assert _beat(client, HOME).status_code == status.HTTP_200_OK
        assert client.delete(reverse("builder:presence")).status_code == (
            status.HTTP_204_NO_CONTENT
        )

        seen = _beat(api_as(staff), HOME, PAGE).json()["documents"]
        assert {(e["id"], e["agent"]) for e in seen[HOME]} == {
            (admin.pk, None),
            (admin.pk, "Claude"),
        }
        assert [(e["id"], e["agent"]) for e in seen[PAGE]] == [(admin.pk, None)]


class TestAgentSaverAndConflict:
    def test_document_responses_carry_agent_and_clear_on_person_save(
        self, admin, app
    ):
        saved = put(bearer(app, admin), "ai edit", 0)
        assert saved.status_code == status.HTTP_200_OK
        assert saved.json()["agent"] == "Claude"
        assert saved.json()["updatedBy"] == {
            "id": admin.pk,
            "name": _display_name(admin),
        }

        detail = api_as(admin).get(
            reverse("builder:document-detail", kwargs={"key": HOME})
        )
        assert detail.json()["agent"] == "Claude"

        listed = api_as(admin).get(reverse("builder:document-list")).json()
        assert listed["results"][0]["agent"] == "Claude"

        person_save = put(api_as(admin), "person edit", 1)
        assert person_save.status_code == status.HTTP_200_OK
        assert person_save.json()["agent"] is None

        detail_after = api_as(admin).get(
            reverse("builder:document-detail", kwargs={"key": HOME})
        )
        assert detail_after.json()["agent"] is None

        listed_after = (
            api_as(admin).get(reverse("builder:document-list")).json()
        )
        assert listed_after["results"][0]["agent"] is None

    def test_conflict_body_carries_agent_when_app_saved_and_null_when_person(
        self, admin, app
    ):
        assert put(bearer(app, admin), "ai edit", 0).status_code == (
            status.HTTP_200_OK
        )

        conflict = put(api_as(admin), "my edit", 0)
        assert conflict.status_code == status.HTTP_409_CONFLICT
        body = conflict.json()
        assert body == {
            "detail": body["detail"],
            "code": "revision_conflict",
            "currentRevision": 1,
            "updatedBy": {"id": admin.pk, "name": _display_name(admin)},
            "updatedAt": body["updatedAt"],
            "agent": "Claude",
        }

        publish_conflict = api_as(admin).post(
            reverse("builder:publish"),
            {"documents": [HOME], "revisions": {HOME: 0}},
            format="json",
        )
        assert publish_conflict.status_code == status.HTTP_409_CONFLICT
        assert publish_conflict.json()["agent"] == "Claude"

        # Now the person saves; a stale app write sees agent=None.
        assert put(api_as(admin), "person edit", 1).status_code == (
            status.HTTP_200_OK
        )
        stale_app = put(bearer(app, admin), "stale ai edit", 1)
        assert stale_app.status_code == status.HTTP_409_CONFLICT
        app_body = stale_app.json()
        assert app_body == {
            "detail": app_body["detail"],
            "code": "revision_conflict",
            "currentRevision": 2,
            "updatedBy": {"id": admin.pk, "name": _display_name(admin)},
            "updatedAt": app_body["updatedAt"],
            "agent": None,
        }
