"""The blog actions: a draft an AI app writes and edits, and what it can
never do to a post shoppers read.

These run the real registry (``agent.actions.areas``) through the
endpoints, so the catalogue, the scope, the role, the store's blog plan
and the record each run leaves are the production ones.
"""

from __future__ import annotations

import io
import json
from datetime import timedelta
from typing import Any
from unittest import mock

from django.core.files.base import ContentFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework import status

from agent.actions.blog import ACTIONS, UpdatePostInputSerializer
from agent.models import AgentChange
from agent.staff import (
    SCOPE_STAFF_BLOG_READ,
    SCOPE_STAFF_BLOG_WRITE,
    STAFF_SCOPE_PERMISSIONS,
)
from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory
from blog.factories.tag import BlogTagFactory
from blog.models.post import BlogPost
from blog.serializers.post import MAX_TAGS_PER_POST
from builder.factories import MediaAssetFactory
from tenant.enum import TenantMembershipRole
from tests.utils.staff_agent import StaffAgentTestCase

LIST = "list_posts"
GET = "get_post"
CREATE = "create_post"
UPDATE = "update_draft_post"
UPDATE_LIVE = "update_published_post"
BLOG_ACTIONS = frozenset(action.name for action in ACTIONS)

TEXTS = {
    "el": {
        "title": "Νέο άρθρο",
        "subtitle": "Σύνοψη",
        "body": "<p>Κείμενο</p>",
    },
    "en": {"title": "A new post", "body": "<p>Text</p>"},
}


class BlogActionTestCase(StaffAgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.owner = self._member(TenantMembershipRole.OWNER)
        self._bearer(self.owner)
        self.category = BlogCategoryFactory()
        self.tags = BlogTagFactory.create_batch(2, active=True)

    def _run(self, name: str, body: dict[str, Any]):
        return self.client.post(
            reverse("agent-staff-action-run", args=[name]),
            data=json.dumps(body),
            content_type="application/json",
        )

    def _catalogue(self) -> list[str]:
        response = self.client.get(reverse("agent-staff-actions"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The blog's own actions: the other areas have tests of their own.
        return [
            entry["name"]
            for entry in response.data["actions"]
            if entry["name"] in BLOG_ACTIONS
        ]

    def _draft(self, **fields: Any) -> BlogPost:
        return BlogPostFactory.create(is_published=False, **fields)


class CatalogueTests(BlogActionTestCase):
    def test_the_owner_is_offered_the_reads_and_the_draft_writes(self) -> None:
        self.assertEqual(
            self._catalogue(), [LIST, GET, CREATE, UPDATE, UPDATE_LIVE]
        )

    def test_each_has_the_tier_and_the_scope_of_its_kind(self) -> None:
        response = self.client.get(reverse("agent-staff-actions"))

        for entry in response.json()["actions"]:
            if entry["name"] not in BLOG_ACTIONS:
                continue
            reads = entry["name"] in (LIST, GET)
            self.assertEqual(
                entry["tier"], "b" if entry["name"] == UPDATE_LIVE else "a"
            )
            self.assertIs(entry["readOnlyHint"], reads)
            self.assertEqual(
                entry["scope"],
                SCOPE_STAFF_BLOG_READ if reads else SCOPE_STAFF_BLOG_WRITE,
            )

    def test_there_is_no_action_that_publishes(self) -> None:
        for entry in self.client.get(reverse("agent-staff-actions")).json()[
            "actions"
        ]:
            properties = entry["inputSchema"]["properties"]
            self.assertFalse(
                {"isPublished", "publishedAt", "featured"} & set(properties)
            )

    def test_a_token_without_the_read_scope_sees_only_the_writes(self) -> None:
        scopes = [
            s for s in STAFF_SCOPE_PERMISSIONS if s != SCOPE_STAFF_BLOG_READ
        ]
        self._bearer(self.owner, scopes)

        self.assertEqual(self._catalogue(), [CREATE, UPDATE, UPDATE_LIVE])

    def test_a_token_without_the_write_scope_sees_only_the_reads(self) -> None:
        scopes = [
            s for s in STAFF_SCOPE_PERMISSIONS if s != SCOPE_STAFF_BLOG_WRITE
        ]
        self._bearer(self.owner, scopes)

        self.assertEqual(self._catalogue(), [LIST, GET])
        response = self._run(CREATE, {"translations": TEXTS})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "scope_not_granted")
        self.assertFalse(BlogPost.objects.exists())

    def test_a_store_without_the_blog_offers_nothing(self) -> None:
        self.tenant.blog_enabled = False
        self.tenant.save()

        self.assertEqual(self._catalogue(), [])
        response = self._run(CREATE, {"translations": TEXTS})
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(BlogPost.objects.exists())

    def test_each_action_asks_for_its_own_permission(self) -> None:
        """The scope's permission is ``blog.change_blogpost``; creating
        needs ``blog.add_blogpost`` as well."""

        def holds(user: Any, permission: str) -> bool:
            return permission != "blog.add_blogpost"

        with mock.patch("agent.actions.registry.role_has_permission", holds):
            self.assertEqual(
                self._catalogue(), [LIST, GET, UPDATE, UPDATE_LIVE]
            )
            response = self._run(CREATE, {"translations": TEXTS})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "permission_denied")
        self.assertFalse(BlogPost.objects.exists())

    def test_changing_a_draft_needs_the_change_permission(self) -> None:
        def holds(user: Any, permission: str) -> bool:
            return permission != "blog.change_blogpost"

        post = self._draft()
        with mock.patch("agent.actions.registry.role_has_permission", holds):
            self.assertEqual(self._catalogue(), [LIST, GET, CREATE])
            response = self._run(
                UPDATE,
                {"post": post.pk, "translations": {"el": {"title": "T"}}},
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "permission_denied")

    def test_a_team_member_with_the_staff_role_may_use_both(self) -> None:
        self._bearer(self._member(TenantMembershipRole.STAFF))

        self.assertEqual(
            self._catalogue(), [LIST, GET, CREATE, UPDATE, UPDATE_LIVE]
        )

    def test_tags_input_schema_publishes_max_items(self) -> None:
        actions = {
            entry["name"]: entry
            for entry in self.client.get(reverse("agent-staff-actions")).json()[
                "actions"
            ]
        }

        for name in (CREATE, UPDATE):
            self.assertEqual(
                actions[name]["inputSchema"]["properties"]["tags"]["maxItems"],
                MAX_TAGS_PER_POST,
            )


class CreatePostTests(BlogActionTestCase):
    def test_it_creates_a_draft_with_every_text(self) -> None:
        response = self._run(
            CREATE,
            {
                "translations": TEXTS,
                "category": self.category.pk,
                "tags": [tag.pk for tag in self.tags],
            },
        )

        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )
        post = BlogPost.objects.get()
        self.assertFalse(post.is_published)
        self.assertIsNone(post.published_at)
        self.assertEqual(post.category, self.category)
        self.assertEqual(set(post.tags.all()), set(self.tags))
        self.assertEqual(
            post.safe_translation_getter("title", language_code="el"),
            "Νέο άρθρο",
        )
        self.assertEqual(
            post.safe_translation_getter("title", language_code="en"),
            "A new post",
        )
        self.assertEqual(
            post.safe_translation_getter("subtitle", language_code="el"),
            "Σύνοψη",
        )
        self.assertTrue(post.slug)
        result = response.json()["result"]
        self.assertEqual(result["id"], post.pk)
        self.assertIs(result["isPublished"], False)
        self.assertEqual(response.json()["state"], "applied")

    def test_it_creates_a_draft_with_its_level(self) -> None:
        response = self._run(CREATE, {"translations": TEXTS, "level": 2})

        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )
        self.assertEqual(BlogPost.objects.get().level, 2)

    def test_it_cannot_publish_even_when_asked_to(self) -> None:
        response = self._run(
            CREATE,
            {
                "translations": TEXTS,
                "isPublished": True,
                "publishedAt": "2020-01-01T00:00:00Z",
                "featured": True,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        post = BlogPost.objects.get()
        self.assertFalse(post.is_published)
        self.assertIsNone(post.published_at)
        self.assertFalse(post.featured)
        self.assertFalse(BlogPost.objects.published().exists())

    def test_the_record_keeps_ids_and_no_text(self) -> None:
        asset = MediaAssetFactory()
        asset.file.save("a.png", ContentFile(_png()), save=True)
        response = self._run(
            CREATE,
            {
                "translations": TEXTS,
                "category": self.category.pk,
                "tags": [tag.pk for tag in self.tags],
                "cover": asset.pk,
            },
        )

        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )
        change = AgentChange.objects.get()
        self.assertEqual(change.action, CREATE)
        self.assertEqual(change.target_type, "blog.BlogPost")
        self.assertEqual(change.target_id, str(BlogPost.objects.get().pk))
        self.assertEqual(
            change.input_ids,
            {
                "category": self.category.pk,
                "tags": sorted(tag.pk for tag in self.tags),
                "cover": asset.pk,
            },
        )
        self.assertNotIn("Νέο άρθρο", json.dumps(change.input_ids))

    def test_the_cover_is_copied_from_the_media_library(self) -> None:
        asset = MediaAssetFactory()
        asset.file.save("cover.png", ContentFile(_png()), save=True)

        self._run(CREATE, {"translations": TEXTS, "cover": asset.pk})

        post = BlogPost.objects.get()
        self.assertTrue(post.image.name.startswith("uploads/blog/"))
        self.assertNotEqual(post.image.name, asset.file.name)
        self.assertEqual((post.image_width, post.image_height), (4, 4))

    def test_an_image_link_is_not_a_cover(self) -> None:
        response = self._run(
            CREATE,
            {"translations": TEXTS, "cover": "https://example.com/a.png"},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cover", response.json()["fields"])
        self.assertFalse(BlogPost.objects.exists())

    def test_a_title_is_required_in_every_language_given(self) -> None:
        response = self._run(
            CREATE,
            {"translations": {"el": {"title": "Ναι"}, "en": {"body": "x"}}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(BlogPost.objects.exists())
        self.assertFalse(AgentChange.objects.exists())

    def test_texts_are_required(self) -> None:
        for body in ({}, {"translations": {}}):
            response = self._run(CREATE, body)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(BlogPost.objects.exists())

    def test_an_unknown_language_is_refused(self) -> None:
        response = self._run(CREATE, {"translations": {"xx": {"title": "T"}}})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_more_tags_than_a_post_carries_are_refused(self) -> None:
        tags = BlogTagFactory.create_batch(MAX_TAGS_PER_POST + 1, active=True)

        with CaptureQueriesContext(connection) as queries:
            response = self._run(
                CREATE,
                {"translations": TEXTS, "tags": [tag.pk for tag in tags]},
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json()["fields"]["tags"][0]["code"], "too_many_tags"
        )
        self.assertEqual(
            [q["sql"] for q in queries if "blog_blogtag" in q["sql"]], []
        )
        self.assertFalse(BlogPost.objects.exists())

    def test_an_inactive_tag_is_refused(self) -> None:
        tag = BlogTagFactory(active=False)

        response = self._run(CREATE, {"translations": TEXTS, "tags": [tag.pk]})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_an_unknown_category_is_refused(self) -> None:
        response = self._run(
            CREATE, {"translations": TEXTS, "category": 987654}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("category", response.json()["fields"])

    def test_a_body_the_rich_text_policy_refuses_saves_nothing(self) -> None:
        response = self._run(
            CREATE,
            {
                "translations": {
                    "el": {
                        "title": "T",
                        "body": '<iframe src="https://evil.example"></iframe>',
                    }
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(BlogPost.objects.exists())
        self.assertFalse(AgentChange.objects.exists())


class UpdateDraftPostTests(BlogActionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.post = self._draft(category=self.category)
        self.post.set_current_language("el")
        self.post.title = "Παλιός τίτλος"
        self.post.subtitle = "Παλιά σύνοψη"
        self.post.save()

    def test_it_changes_only_what_is_given(self) -> None:
        response = self._run(
            UPDATE,
            {
                "post": self.post.pk,
                "translations": {"el": {"title": "Νέος τίτλος"}},
                "tags": [tag.pk for tag in self.tags],
            },
        )

        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )
        post = BlogPost.objects.get(pk=self.post.pk)
        self.assertEqual(
            post.safe_translation_getter("title", language_code="el"),
            "Νέος τίτλος",
        )
        self.assertEqual(
            post.safe_translation_getter("subtitle", language_code="el"),
            "Παλιά σύνοψη",
        )
        self.assertEqual(set(post.tags.all()), set(self.tags))
        self.assertEqual(post.category, self.category)
        self.assertFalse(post.is_published)
        change = AgentChange.objects.get()
        self.assertEqual(change.action, UPDATE)
        self.assertEqual(change.input_ids["post"], self.post.pk)

    def test_it_adds_a_language(self) -> None:
        response = self._run(
            UPDATE,
            {
                "post": self.post.pk,
                "translations": {"en": {"title": "English"}},
            },
        )

        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )
        post = BlogPost.objects.get(pk=self.post.pk)
        self.assertEqual(
            post.safe_translation_getter("title", language_code="en"), "English"
        )
        self.assertEqual(
            post.safe_translation_getter("title", language_code="el"),
            "Παλιός τίτλος",
        )

    def test_a_published_post_is_refused_and_left_alone(self) -> None:
        live = BlogPostFactory(is_published=True)
        title = live.safe_translation_getter("title", language_code="el")

        response = self._run(
            UPDATE,
            {"post": live.pk, "translations": {"el": {"title": "Overwritten"}}},
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "post_is_published")
        live = BlogPost.objects.get(pk=live.pk)
        self.assertEqual(
            live.safe_translation_getter("title", language_code="el"), title
        )
        self.assertFalse(AgentChange.objects.exists())

    def test_a_scheduled_post_is_refused_too(self) -> None:
        scheduled = BlogPostFactory(
            is_published=True, published_at=timezone.now() + timedelta(days=3)
        )

        response = self._run(
            UPDATE,
            {
                "post": scheduled.pk,
                "translations": {"el": {"title": "Changed"}},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_it_sets_and_keeps_the_level(self) -> None:
        for body, level in (
            ({"level": 3}, 3),
            ({"translations": {"el": {"title": "Άλλος τίτλος"}}}, 3),
        ):
            response = self._run(UPDATE, {"post": self.post.pk, **body})

            self.assertEqual(
                response.status_code, status.HTTP_200_OK, response.content
            )
            self.assertEqual(response.json()["result"]["level"], level)
            self.assertEqual(BlogPost.objects.get(pk=self.post.pk).level, level)

    def test_a_level_that_is_none_of_the_three_is_refused(self) -> None:
        for level in (4, None):
            response = self._run(UPDATE, {"post": self.post.pk, "level": level})

            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(list(response.json()["fields"]), ["level"])
        self.assertIsNone(BlogPost.objects.get(pk=self.post.pk).level)

    def test_it_cannot_publish(self) -> None:
        response = self._run(
            UPDATE,
            {
                "post": self.post.pk,
                "isPublished": True,
                "translations": {"el": {"title": "Same"}},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(BlogPost.objects.get(pk=self.post.pk).is_published)

    def test_it_needs_something_to_change(self) -> None:
        response = self._run(UPDATE, {"post": self.post.pk})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(AgentChange.objects.exists())

    def test_an_unknown_post_is_refused(self) -> None:
        response = self._run(
            UPDATE, {"post": 987654, "translations": {"el": {"title": "T"}}}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("post", response.json()["fields"])

    def test_a_title_cannot_be_emptied(self) -> None:
        response = self._run(
            UPDATE,
            {"post": self.post.pk, "translations": {"el": {"title": "   "}}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json()["fields"]["translations"]["el"]["title"][0]["code"],
            "title_required",
        )
        self.assertEqual(
            BlogPost.objects.get(pk=self.post.pk).safe_translation_getter(
                "title", language_code="el"
            ),
            "Παλιός τίτλος",
        )
        self.assertFalse(AgentChange.objects.exists())

    def test_a_language_the_post_lacks_needs_a_title(self) -> None:
        self.post.translations.filter(language_code="en").delete()

        response = self._run(
            UPDATE,
            {"post": self.post.pk, "translations": {"en": {"subtitle": "x"}}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json()["fields"]["translations"]["en"]["title"][0]["code"],
            "title_required",
        )
        self.assertFalse(
            self.post.translations.filter(language_code="en").exists()
        )

    def test_a_language_the_post_has_keeps_its_title_when_left_out(
        self,
    ) -> None:
        response = self._run(
            UPDATE,
            {"post": self.post.pk, "translations": {"el": {"subtitle": "Νέα"}}},
        )

        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )

    def test_a_post_deleted_after_the_check_is_the_unknown_posts_400(
        self,
    ) -> None:
        validate = UpdatePostInputSerializer.validate
        body = {"post": self.post.pk, "translations": {"el": {"title": "T"}}}

        def validate_then_delete(serializer, attrs):
            checked = validate(serializer, attrs)
            BlogPost.objects.filter(pk=self.post.pk).delete()
            return checked

        with mock.patch.object(
            UpdatePostInputSerializer, "validate", validate_then_delete
        ):
            response = self._run(UPDATE, body)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json(), self._run(UPDATE, body).json())
        self.assertFalse(AgentChange.objects.exists())

    def test_a_failed_change_leaves_the_draft_as_it_was(self) -> None:
        response = self._run(
            UPDATE,
            {
                "post": self.post.pk,
                "translations": {"el": {"title": "Half"}},
                "cover": 987654,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        post = BlogPost.objects.get(pk=self.post.pk)
        self.assertEqual(
            post.safe_translation_getter("title", language_code="el"),
            "Παλιός τίτλος",
        )


class ReadPostsTests(BlogActionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.draft = self._draft()
        self.live = BlogPostFactory.create(is_published=True)
        self.scheduled = BlogPostFactory.create(
            is_published=True, published_at=timezone.now() + timedelta(days=2)
        )

    def _read(self, name: str, body: dict[str, Any]):
        return self.client.post(
            reverse("agent-staff-action-read", args=[name]),
            data=json.dumps(body),
            content_type="application/json",
        )

    def _list(self, **body: Any) -> dict[str, Any]:
        response = self._read(LIST, body)
        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )
        return response.json()["result"]

    def test_the_list_names_each_posts_state(self) -> None:
        result = self._list()

        self.assertEqual(result["count"], 3)
        self.assertEqual(
            {row["id"]: row["state"] for row in result["results"]},
            {
                self.draft.pk: "draft",
                self.live.pk: "published",
                self.scheduled.pk: "scheduled",
            },
        )
        self.assertFalse(AgentChange.objects.exists())

    def test_the_list_filters_by_state(self) -> None:
        for state, post in (
            ("draft", self.draft),
            ("published", self.live),
            ("scheduled", self.scheduled),
        ):
            ids = [row["id"] for row in self._list(state=state)["results"]]
            self.assertEqual(ids, [post.pk], state)

    def test_an_unknown_state_is_refused_like_a_write_is(self) -> None:
        response = self._read(LIST, {"state": "deleted"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("state", response.json()["fields"])

    def test_the_list_searches_titles(self) -> None:
        self.draft.set_current_language("el")
        self.draft.title = "Ξεχωριστός τίτλος"
        self.draft.save()

        result = self._list(search="Ξεχωριστός")

        self.assertEqual([r["id"] for r in result["results"]], [self.draft.pk])
        self.assertEqual(result["count"], 1)

    def test_the_list_pages(self) -> None:
        first = self._list(limit=2)
        second = self._list(limit=2, offset=2)

        self.assertEqual(first["count"], 3)
        self.assertEqual(len(first["results"]), 2)
        self.assertEqual(len(second["results"]), 1)
        self.assertFalse(
            {r["id"] for r in first["results"]}
            & {r["id"] for r in second["results"]}
        )

    def test_every_input_is_capped_and_validated(self) -> None:
        for body in (
            {"limit": 0},
            {"limit": 10_000},
            {"offset": -1},
            {"offset": 10**9},
            {"search": "x" * 1000},
        ):
            response = self._read(LIST, body)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, body
            )

    def test_one_post_comes_with_its_texts_tags_and_category(self) -> None:
        self.draft.category = self.category
        self.draft.save()
        self.draft.tags.add(*self.tags)

        response = self._read(GET, {"post": self.draft.pk})

        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )
        body = response.json()["result"]
        self.assertEqual(body["id"], self.draft.pk)
        self.assertEqual(body["state"], "draft")
        self.assertEqual(body["category"], self.category.pk)
        self.assertEqual(set(body["tags"]), {tag.pk for tag in self.tags})
        self.assertEqual(
            body["translations"]["el"]["title"],
            self.draft.safe_translation_getter("title", language_code="el"),
        )

    def test_an_unknown_post_is_the_writes_400(self) -> None:
        response = self._read(GET, {"post": 987654})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("post", response.json()["fields"])

    def test_the_write_route_does_not_run_a_read(self) -> None:
        response = self._run(LIST, {})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_without_the_read_scope_nothing_is_read(self) -> None:
        scopes = [
            s for s in STAFF_SCOPE_PERMISSIONS if s != SCOPE_STAFF_BLOG_READ
        ]
        self._bearer(self.owner, scopes)

        response = self._read(LIST, {})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "scope_not_granted")

    def test_a_store_without_the_blog_answers_404(self) -> None:
        self.tenant.blog_enabled = False
        self.tenant.save()

        self.assertEqual(
            self._read(LIST, {}).status_code, status.HTTP_404_NOT_FOUND
        )


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    return buffer.getvalue()
