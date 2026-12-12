"""``/api/v1/agent/staff/blog/*``: an AI app finds the drafts it may change."""

from __future__ import annotations

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from agent.staff import SCOPE_STAFF_BLOG_READ, STAFF_SCOPE_PERMISSIONS
from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory
from blog.factories.tag import BlogTagFactory
from tenant.enum import TenantMembershipRole
from tests.utils.staff_agent import StaffAgentTestCase


class BlogReadTests(StaffAgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.owner = self._member(TenantMembershipRole.OWNER)
        self._bearer(self.owner)
        self.draft = BlogPostFactory.create(is_published=False)
        self.live = BlogPostFactory.create(is_published=True)
        self.scheduled = BlogPostFactory.create(
            is_published=True, published_at=timezone.now() + timedelta(days=2)
        )

    def _list(self, **query):
        return self.client.get(reverse("agent-staff-blog-posts"), query)

    def test_the_list_names_each_posts_state(self) -> None:
        response = self._list()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        states = {row["id"]: row["state"] for row in response.json()}
        self.assertEqual(
            states,
            {
                self.draft.pk: "draft",
                self.live.pk: "published",
                self.scheduled.pk: "scheduled",
            },
        )

    def test_the_list_filters_by_state(self) -> None:
        for state, post in (
            ("draft", self.draft),
            ("published", self.live),
            ("scheduled", self.scheduled),
        ):
            ids = [row["id"] for row in self._list(state=state).json()]
            self.assertEqual(ids, [post.pk], state)

    def test_an_unknown_state_is_refused(self) -> None:
        response = self._list(state="deleted")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_list_searches_titles_and_honours_the_limit(self) -> None:
        self.draft.set_current_language("el")
        self.draft.title = "Ξεχωριστός τίτλος"
        self.draft.save()

        found = self._list(search="Ξεχωριστός").json()
        limited = self._list(limit=1).json()

        self.assertEqual([row["id"] for row in found], [self.draft.pk])
        self.assertEqual(len(limited), 1)

    def test_one_post_comes_with_its_texts_tags_and_category(self) -> None:
        category = BlogCategoryFactory()
        tag = BlogTagFactory(active=True)
        self.draft.category = category
        self.draft.save()
        self.draft.tags.add(tag)

        response = self.client.get(
            reverse("agent-staff-blog-post", args=[self.draft.pk])
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertEqual(body["id"], self.draft.pk)
        self.assertEqual(body["state"], "draft")
        self.assertEqual(body["category"], category.pk)
        self.assertEqual(body["tags"], [tag.pk])
        self.assertEqual(
            body["translations"]["el"]["title"],
            self.draft.safe_translation_getter("title", language_code="el"),
        )

    def test_an_unknown_post_is_a_404(self) -> None:
        response = self.client.get(reverse("agent-staff-blog-post", args=[0]))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_a_token_without_the_read_scope_reads_nothing(self) -> None:
        scopes = [
            s for s in STAFF_SCOPE_PERMISSIONS if s != SCOPE_STAFF_BLOG_READ
        ]
        self._bearer(self.owner, scopes)

        self.assertEqual(self._list().status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.get(
                reverse("agent-staff-blog-post", args=[self.draft.pk])
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_a_store_without_the_blog_answers_404(self) -> None:
        self.tenant.blog_enabled = False
        self.tenant.save()

        self.assertEqual(self._list().status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.get(
                reverse("agent-staff-blog-post", args=[self.draft.pk])
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
