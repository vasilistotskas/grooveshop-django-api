"""``update_published_post``: a change to what shoppers read is proposed
by the AI app and made only when a person approves it.

The first tier B action of the real registry, run through the endpoints
and ``proposals.apply``, with the texts input tier B and C actions share.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from rest_framework import status

from agent.actions import proposals
from agent.actions.areas import REGISTRY
from agent.admin import proposal_rows
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from blog.factories.author import BlogAuthorFactory
from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory
from blog.factories.tag import BlogTagFactory
from blog.models.post import BlogPost
from blog.serializers.post import MAX_TAGS_PER_POST
from tenant.enum import TenantMembershipRole
from tests.utils.staff import stamp_platform_identity
from tests.utils.staff_agent import StaffAgentTestCase

NAME = "update_published_post"
OLD_TITLE = "Παλιός τίτλος"
NEW_TITLE = "Νέος τίτλος"


class PublishedPostTestCase(StaffAgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.owner = self._member(TenantMembershipRole.OWNER)
        self._bearer(self.owner)
        self.approver = stamp_platform_identity(self.owner)
        self.category = BlogCategoryFactory()
        self.other_category = BlogCategoryFactory()
        self.tag, self.other_tag = BlogTagFactory.create_batch(2, active=True)
        self.post = self._post(is_published=True)
        self.post.tags.set([self.tag])

    def _post(self, **fields: Any) -> BlogPost:
        post = BlogPostFactory.create(
            category=self.category, author=BlogAuthorFactory(), **fields
        )
        post.set_current_language("el")
        post.title = OLD_TITLE
        post.body = "<p>Παλιό κείμενο</p>"
        post.save()
        return post

    def _run(self, body: dict[str, Any], name: str = NAME) -> Any:
        return self.client.post(
            reverse("agent-staff-action-run", args=[name]),
            data=json.dumps(body),
            content_type="application/json",
        )

    def _retitle(self, post: BlogPost | None = None) -> dict[str, Any]:
        return {
            "post": (post or self.post).pk,
            "translations": {"el": {"title": NEW_TITLE}},
        }

    def _proposal(self, body: dict[str, Any]) -> AgentChange:
        response = self._run(body)
        self.assertEqual(
            response.status_code, status.HTTP_202_ACCEPTED, response.content
        )
        return AgentChange.objects.get(pk=response.data["change"])

    def _text(self, name: str = "title", language: str = "el") -> Any:
        post = BlogPost.objects.get(pk=self.post.pk)
        return post.safe_translation_getter(name, language_code=language)


class ProposeAndApplyTests(PublishedPostTestCase):
    def test_it_is_offered_as_a_tier_b_write(self) -> None:
        response = self.client.get(reverse("agent-staff-actions"))

        entry = next(e for e in response.json()["actions"] if e["name"] == NAME)
        self.assertEqual(entry["tier"], Tier.B.value)
        self.assertIs(entry["readOnlyHint"], False)
        texts = entry["inputSchema"]["$defs"]["BlogPostTextsRequest"][
            "properties"
        ]
        self.assertEqual(texts["title"]["maxLength"], 255)
        self.assertEqual(texts["seoTitle"]["maxLength"], 70)
        self.assertEqual(
            texts["body"]["maxLength"], settings.STAFF_AGENT_TEXT_MAX_LENGTH
        )
        self.assertEqual(
            entry["inputSchema"]["properties"]["tags"]["maxItems"],
            MAX_TAGS_PER_POST,
        )

    def test_proposing_changes_nothing(self) -> None:
        change = self._proposal(self._retitle())

        self.assertEqual(self._text(), OLD_TITLE)
        self.assertEqual(change.state, ChangeState.PROPOSED)
        self.assertEqual(
            change.input,
            {
                "post": self.post.pk,
                "translations": {"el": {"title": NEW_TITLE}},
            },
        )

    def test_approving_changes_what_was_named_and_keeps_the_post_live(
        self,
    ) -> None:
        change = self._proposal(
            {
                "post": self.post.pk,
                "translations": {
                    "el": {"title": NEW_TITLE},
                    "en": {"title": "New", "body": "<p>Text</p>"},
                },
                "category": self.other_category.pk,
                "tags": [self.other_tag.pk],
            }
        )

        proposals.apply(change.pk, self.approver)

        post = BlogPost.objects.get(pk=self.post.pk)
        self.assertEqual(self._text(), NEW_TITLE)
        self.assertEqual(self._text("body"), "<p>Παλιό κείμενο</p>")
        self.assertEqual(self._text("body", "en"), "<p>Text</p>")
        self.assertEqual(post.category, self.other_category)
        self.assertEqual(list(post.tags.all()), [self.other_tag])
        self.assertIs(post.is_published, True)
        self.assertEqual(post.author_id, self.post.author_id)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.APPLIED)
        self.assertEqual(
            change.input_ids,
            {
                "post": self.post.pk,
                "category": self.other_category.pk,
                "tags": [self.other_tag.pk],
            },
        )

    def test_a_scheduled_post_is_changed_the_same_way(self) -> None:
        when = timezone.now() + timedelta(days=3)
        post = self._post(is_published=True, published_at=when)
        change = self._proposal(self._retitle(post))

        proposals.apply(change.pk, self.approver)

        post = BlogPost.objects.get(pk=post.pk)
        self.assertEqual(post.title, NEW_TITLE)
        self.assertEqual(post.published_at, when)

    def test_a_draft_is_refused_and_nothing_is_proposed(self) -> None:
        draft = self._post(is_published=False)

        response = self._run(self._retitle(draft))

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "post_is_draft")
        self.assertFalse(AgentChange.objects.exists())

    def test_the_draft_action_still_refuses_the_published_post(self) -> None:
        response = self._run(self._retitle(), "update_draft_post")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "post_is_published")
        self.assertEqual(self._text(), OLD_TITLE)


class StaleTests(PublishedPostTestCase):
    def _assert_refused(self, change: AgentChange, code: str) -> None:
        with self.assertRaises(Exception) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), code)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def test_a_text_edited_since_is_not_overwritten(self) -> None:
        change = self._proposal(self._retitle())
        post = BlogPost.objects.get(pk=self.post.pk)
        post.set_current_language("el")
        post.title = "Από το διαχειριστικό"
        post.save()

        self._assert_refused(change, "proposal_stale")
        self.assertEqual(self._text(), "Από το διαχειριστικό")

    def test_tags_changed_since_are_not_overwritten(self) -> None:
        change = self._proposal(
            {"post": self.post.pk, "tags": [self.other_tag.pk]}
        )
        self.post.tags.set([])

        self._assert_refused(change, "proposal_stale")
        self.assertFalse(self.post.tags.exists())

    def test_a_category_changed_since_is_not_overwritten(self) -> None:
        change = self._proposal(
            {"post": self.post.pk, "category": self.other_category.pk}
        )
        third = BlogCategoryFactory()
        BlogPost.objects.filter(pk=self.post.pk).update(category=third)

        self._assert_refused(change, "proposal_stale")

    def test_an_edit_of_what_the_proposal_leaves_alone_is_not_stale(
        self,
    ) -> None:
        change = self._proposal(self._retitle())
        post = BlogPost.objects.get(pk=self.post.pk)
        post.category = self.other_category
        post.set_current_language("el")
        post.subtitle = "Νέα σύνοψη"
        post.save()

        proposals.apply(change.pk, self.approver)

        self.assertEqual(self._text(), NEW_TITLE)
        self.assertEqual(self._text("subtitle"), "Νέα σύνοψη")

    def test_a_post_returned_to_draft_since_is_refused(self) -> None:
        change = self._proposal(self._retitle())
        BlogPost.objects.filter(pk=self.post.pk).update(is_published=False)

        self._assert_refused(change, "post_is_draft")
        self.assertEqual(self._text(), OLD_TITLE)
        # The page of the change still opens, with nothing to compare.
        with translation.override("en"):
            rows = proposal_rows(REGISTRY.get(NAME), change.input)
        self.assertEqual(rows[-1], ("Texts / Greek / Title", NEW_TITLE, "—"))


class ApprovalPageTests(PublishedPostTestCase):
    def test_each_value_is_shown_beside_the_one_it_replaces(self) -> None:
        change = self._proposal(
            {
                **self._retitle(),
                "category": self.other_category.pk,
                "tags": [self.other_tag.pk],
            }
        )

        def named(obj: Any) -> str:
            # Read again: a name comes in the language it was read in.
            return f"{type(obj).objects.get(pk=obj.pk)} ({obj.pk})"

        with translation.override("en"):
            self.assertEqual(
                proposal_rows(REGISTRY.get(NAME), change.input),
                [
                    (
                        "Category",
                        named(self.other_category),
                        named(self.category),
                    ),
                    ("Tags", named(self.other_tag), named(self.tag)),
                    ("Post", named(self.post), "—"),
                    ("Texts / Greek / Title", NEW_TITLE, OLD_TITLE),
                ],
            )


class InputTests(PublishedPostTestCase):
    def _refused(self, body: dict[str, Any]) -> dict[str, Any]:
        response = self._run({"post": self.post.pk, **body})
        self.assertEqual(
            response.status_code,
            status.HTTP_400_BAD_REQUEST,
            response.content,
        )
        self.assertFalse(AgentChange.objects.exists())
        return response.json()["fields"]

    def test_a_language_the_store_does_not_have_is_refused(self) -> None:
        fields = self._refused({"translations": {"fr": {"title": "Titre"}}})

        self.assertEqual(list(fields["translations"]), ["fr"])

    def test_no_language_at_all_is_refused(self) -> None:
        self.assertIn("translations", self._refused({"translations": {}}))

    def test_a_blank_title_is_refused(self) -> None:
        fields = self._refused({"translations": {"el": {"title": " "}}})

        self.assertIn("title", fields["translations"]["el"])

    def test_a_text_past_its_length_is_refused(self) -> None:
        fields = self._refused(
            {
                "translations": {
                    "el": {
                        "seoTitle": "x" * 71,
                        "body": "x"
                        * (settings.STAFF_AGENT_TEXT_MAX_LENGTH + 1),
                    }
                }
            }
        )

        self.assertEqual(
            sorted(fields["translations"]["el"]), ["body", "seoTitle"]
        )

    def test_markup_the_store_would_drop_is_refused(self) -> None:
        fields = self._refused(
            {"translations": {"el": {"body": "<script>x()</script>"}}}
        )

        self.assertIn("body", fields["translations"]["el"])

    def test_too_many_tags_are_refused_before_any_is_looked_up(self) -> None:
        with CaptureQueriesContext(connection) as queries:
            fields = self._refused(
                {"tags": list(range(1, MAX_TAGS_PER_POST + 2))}
            )

        self.assertIn("tags", fields)
        self.assertFalse(
            [q for q in queries.captured_queries if "blog_blogtag" in q["sql"]]
        )
