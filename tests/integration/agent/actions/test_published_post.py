"""``update_published_post``: a change to what shoppers read is proposed
by the AI app and made only when a person approves it.

The first tier B action of the real registry, run through the endpoints
and ``proposals.apply``, with the texts input tier B and C actions share.
"""

from __future__ import annotations

import io
import time
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from PIL import Image
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from agent.actions import proposals
from agent.actions.areas import REGISTRY
from agent.actions.blog import UpdatePostInputSerializer
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.proposal_page import read_proposal, refusal_text
from blog.factories.author import BlogAuthorFactory
from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory
from blog.factories.series import BlogSeriesFactory
from blog.factories.tag import BlogTagFactory
from blog.models.post import BlogPost
from blog.serializers.post import MAX_TAGS_PER_POST
from builder.factories import MediaAssetFactory
from tests.utils.real_actions import RealActionsTestCase

NAME = "update_published_post"
OLD_TITLE = "Παλιός τίτλος"
NEW_TITLE = "Νέος τίτλος"


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    return buffer.getvalue()


class PublishedPostTestCase(RealActionsTestCase):
    def setUp(self) -> None:
        super().setUp()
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

    def _retitle(self, post: BlogPost | None = None) -> dict[str, Any]:
        return {
            "post": (post or self.post).pk,
            "translations": {"el": {"title": NEW_TITLE}},
        }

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
        change = self._proposal(NAME, self._retitle())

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
            NAME,
            {
                "post": self.post.pk,
                "translations": {
                    "el": {"title": NEW_TITLE},
                    "en": {"title": "New", "body": "<p>Text</p>"},
                },
                "category": self.other_category.pk,
                "tags": [self.other_tag.pk],
            },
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
        change = self._proposal(NAME, self._retitle(post))

        proposals.apply(change.pk, self.approver)

        post = BlogPost.objects.get(pk=post.pk)
        self.assertEqual(post.title, NEW_TITLE)
        self.assertEqual(post.published_at, when)

    def test_a_draft_is_refused_and_nothing_is_proposed(self) -> None:
        draft = self._post(is_published=False)

        response = self._run(NAME, self._retitle(draft))

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "post_is_draft")
        self.assertFalse(AgentChange.objects.exists())

    def test_the_draft_action_still_refuses_the_published_post(self) -> None:
        response = self._run("update_draft_post", self._retitle())

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "post_is_published")
        self.assertEqual(self._text(), OLD_TITLE)


class StaleTests(PublishedPostTestCase):
    def _assert_refused(self, change: AgentChange, code: str) -> None:
        with self.assertRaises(APIException) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), code)
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def test_a_text_edited_since_is_not_overwritten(self) -> None:
        change = self._proposal(NAME, self._retitle())
        post = BlogPost.objects.get(pk=self.post.pk)
        post.set_current_language("el")
        post.title = "Από το διαχειριστικό"
        post.save()

        self._assert_refused(change, "proposal_stale")
        self.assertEqual(self._text(), "Από το διαχειριστικό")

    def test_tags_changed_since_are_not_overwritten(self) -> None:
        change = self._proposal(
            NAME, {"post": self.post.pk, "tags": [self.other_tag.pk]}
        )
        self.post.tags.set([])

        self._assert_refused(change, "proposal_stale")
        self.assertFalse(self.post.tags.exists())

    def test_a_category_changed_since_is_not_overwritten(self) -> None:
        change = self._proposal(
            NAME,
            {"post": self.post.pk, "category": self.other_category.pk},
        )
        third = BlogCategoryFactory()
        BlogPost.objects.filter(pk=self.post.pk).update(category=third)

        self._assert_refused(change, "proposal_stale")

    def test_a_level_changed_since_is_not_overwritten(self) -> None:
        change = self._proposal(NAME, {"post": self.post.pk, "level": 3})
        BlogPost.objects.filter(pk=self.post.pk).update(level=1)

        self._assert_refused(change, "proposal_stale")
        self.assertEqual(BlogPost.objects.get(pk=self.post.pk).level, 1)

    def test_an_edit_of_what_the_proposal_leaves_alone_is_not_stale(
        self,
    ) -> None:
        change = self._proposal(NAME, self._retitle())
        post = BlogPost.objects.get(pk=self.post.pk)
        post.category = self.other_category
        post.set_current_language("el")
        post.subtitle = "Νέα σύνοψη"
        post.save()

        proposals.apply(change.pk, self.approver)

        self.assertEqual(self._text(), NEW_TITLE)
        self.assertEqual(self._text("subtitle"), "Νέα σύνοψη")

    def test_a_post_returned_to_draft_since_is_refused(self) -> None:
        change = self._proposal(NAME, self._retitle())
        BlogPost.objects.filter(pk=self.post.pk).update(is_published=False)

        self._assert_refused(change, "post_is_draft")
        self.assertEqual(self._text(), OLD_TITLE)
        # The page of the change still opens, with nothing to compare.
        with translation.override("en"):
            rows = read_proposal(REGISTRY.get(NAME), change.input).rows
        self.assertEqual(rows[-1], ("Texts / Greek / Title", NEW_TITLE, "—"))


class ApprovalPageTests(PublishedPostTestCase):
    def test_each_value_is_shown_beside_the_one_it_replaces(self) -> None:
        change = self._proposal(
            NAME,
            {
                **self._retitle(),
                "category": self.other_category.pk,
                "tags": [self.other_tag.pk],
            },
        )

        def named(obj: Any) -> str:
            # Read again: a name comes in the language it was read in.
            return f"{type(obj).objects.get(pk=obj.pk)} ({obj.pk})"

        with translation.override("en"):
            self.assertEqual(
                read_proposal(REGISTRY.get(NAME), change.input).rows,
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
        response = self._run(NAME, {"post": self.post.pk, **body})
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


class StoredIsShownTests(PublishedPostTestCase):
    """What the person approves is what is written: the input is stored as
    the save would store it."""

    def _body(self, value: str, name: str = "body") -> dict[str, Any]:
        return {
            "post": self.post.pk,
            "translations": {"el": {name: value}},
        }

    def test_the_stored_text_is_what_approval_writes(self) -> None:
        for name, column, given, stored in (
            (
                "body",
                "body",
                "<p>Νέο</p> <!-- keep the rest as it is -->",
                "<p>Νέο</p>",
            ),
            ("body", "body", "<p>Νέο</p><h2></h2>", "<p>Νέο</p>"),
            (
                "seoDescription",
                "seo_description",
                "Tea &amp;amp;lt;green&amp;amp;gt; &amp;amp;amp; black",
                "Tea & black",
            ),
        ):
            with self.subTest(given=given):
                change = self._proposal(NAME, self._body(given, name))

                kept = change.input["translations"]["el"][column]
                self.assertEqual(kept, stored)
                proposals.apply(change.pk, self.approver)
                self.assertEqual(self._text(column), stored)

    def test_approving_leaves_the_texts_it_does_not_name_as_stored(
        self,
    ) -> None:
        """A column saved before the normalisers read otherwise today: a
        change of the title writes the title alone."""
        stored = {
            "seo_description": "Tea &lt;green&gt;",
            "body": "<p>Παλιό</p><!-- kept -->",
        }
        rows = self.post.translations.filter(language_code="el")
        rows.update(**stored)
        change = self._proposal(NAME, self._retitle())

        proposals.apply(change.pk, self.approver)

        self.assertEqual(rows.values(*stored).get(), stored)
        self.assertEqual(self._text(), NEW_TITLE)

    def test_a_text_the_save_would_empty_is_refused(self) -> None:
        for name, given in (
            ("body", "<!-- keep the article as it is -->"),
            ("body", "<h2></h2>"),
            ("seoDescription", "<img alt='great text'>"),
        ):
            with self.subTest(given=given):
                response = self._run(NAME, self._body(given, name))

                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST
                )
                self.assertIn(
                    name, response.json()["fields"]["translations"]["el"]
                )
        self.assertFalse(AgentChange.objects.exists())

    def test_a_body_normalising_makes_too_long_is_refused(self) -> None:
        link = '<a href="https://webside.gr/">a</a>'
        body = link * (settings.STAFF_AGENT_TEXT_MAX_LENGTH // len(link))

        response = self._run(NAME, self._body(body))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("body", response.json()["fields"]["translations"]["el"])

    def test_a_change_that_would_change_nothing_is_refused(self) -> None:
        for texts in ({}, {"content": "<p>x</p>"}):
            with self.subTest(texts=texts):
                response = self._run(
                    NAME,
                    {"post": self.post.pk, "translations": {"el": texts}},
                )

                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST
                )
                self.assertIn("el", response.json()["fields"]["translations"])
        self.assertFalse(AgentChange.objects.exists())

    def test_a_title_nobody_could_see_is_refused(self) -> None:
        zero_width, right_to_left = chr(0x200B), chr(0x202E)
        for title in (zero_width, f" {right_to_left}{zero_width} "):
            response = self._run(NAME, self._body(title, "title"))

            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class PageShowsChangesTests(PublishedPostTestCase):
    """The approval page shows what changes, so a person can see it."""

    PARAGRAPHS = "".join(f"<p>Παράγραφος {n}.</p>" for n in range(1, 30))

    def setUp(self) -> None:
        super().setUp()
        self.post.set_current_language("el")
        self.post.body = (
            self.PARAGRAPHS + '<p><a href="https://webside.gr/a">δείτε</a></p>'
        )
        self.post.subtitle = "Σύνοψη"
        self.post.save()

    def _rows(self, texts: dict[str, str]) -> dict[str, tuple[str, str]]:
        change = self._proposal(
            NAME, {"post": self.post.pk, "translations": {"el": texts}}
        )
        with translation.override("en"):
            rows = read_proposal(REGISTRY.get(NAME), change.input).rows
        return {label: (str(new), str(old)) for label, new, old in rows}

    def test_a_long_text_shows_its_changed_parts_only(self) -> None:
        assert self.post.body is not None
        body = self.post.body.replace("Παράγραφος 15.", "Άλλη παράγραφος.")

        new, old = self._rows({"body": body})["Texts / Greek / Body"]

        self.assertIn("<ins>&lt;p&gt;Άλλη παράγραφος.", new)
        self.assertIn("<del>&lt;p&gt;Παράγραφος 15.", old)
        for unchanged in ("Παράγραφος 2.", "Παράγραφος 28."):
            self.assertNotIn(unchanged, new + old)

    def test_a_look_alike_link_shows_its_real_host(self) -> None:
        # The "e" of this host is the Cyrillic letter.
        assert self.post.body is not None
        body = self.post.body.replace(
            "https://webside.gr/a", f"https://w{chr(0x435)}bside.gr/a"
        )

        new, old = self._rows({"body": body})["Texts / Greek / Body"]

        self.assertIn("Addresses added:", new)
        host = f"w{chr(0x435)}bside".encode("idna").decode()
        self.assertIn(f"https://{host}.gr/a", new)
        self.assertIn("Addresses removed:", old)
        self.assertIn("https://webside.gr/a", old)

    def test_a_level_is_named_beside_the_one_it_replaces(self) -> None:
        BlogPost.objects.filter(pk=self.post.pk).update(level=1)
        change = self._proposal(NAME, {"post": self.post.pk, "level": 2})

        with translation.override("en"):
            rows = read_proposal(REGISTRY.get(NAME), change.input).rows

        self.assertIn(("Level", "Medium", "Easy"), rows)

    def test_a_line_break_alone_is_a_shown_change(self) -> None:
        assert self.post.body is not None
        body = self.post.body.replace("</p><p>", "</p>\n<p>")

        new, old = self._rows({"body": body})["Texts / Greek / Body"]

        self.assertIn("⏎", new)
        self.assertNotIn("(empty)", new + old)

    def test_an_address_is_shown_as_a_browser_reads_it(self) -> None:
        look_alike = f"w{chr(0x435)}bside.gr"
        host = f"w{chr(0x435)}bside".encode("idna").decode() + ".gr"
        backslash = chr(92)
        for address, shown in (
            (f"https:///{look_alike}/a", f"https://{host}/a"),
            (f"/{backslash}{look_alike}/a", f"//{host}/a"),
            (
                f"https://{look_alike}{backslash}@good.example/a",
                f"https://{host}/@good.example/a",
            ),
            ("https://faß.de/a", "https://xn--fa-hia.de/a"),
            (
                "https://me@w%D0%B5bside.gr:8443/a",
                f"https://me@{host}:8443/a",
            ),
        ):
            with self.subTest(address=address):
                assert self.post.body is not None
                body = self.post.body.replace("https://webside.gr/a", address)

                new, _old = self._rows({"body": body})["Texts / Greek / Body"]

                self.assertIn(f"<div>{shown}</div>", new)

    def test_a_line_break_in_a_short_text_is_printed(self) -> None:
        new, old = self._rows({"subtitle": "Σύν\nοψη\tτέλος"})[
            "Texts / Greek / Subtitle"
        ]

        self.assertEqual((new, old), ("Σύν⏎οψη⇥τέλος", "Σύνοψη"))

    def test_a_text_of_repeated_parts_is_compared_at_once(self) -> None:
        lines = "x\n" * 16000
        rows = self.post.translations.filter(language_code="el")
        rows.update(body=lines)
        change = self._proposal(
            NAME,
            {
                "post": self.post.pk,
                "translations": {
                    "el": {"body": lines[:16000] + "y" + lines[16001:]}
                },
            },
        )

        started = time.perf_counter()
        read_proposal(REGISTRY.get(NAME), change.input)

        self.assertLess(time.perf_counter() - started, 5)

    def test_hidden_characters_are_printed(self) -> None:
        new, _old = self._rows({"title": f"abc {chr(0x202E)}gnp.exe"})[
            "Texts / Greek / Title"
        ]

        self.assertEqual(
            new, "abc " + chr(0x27E8) + "U+202E" + chr(0x27E9) + "gnp.exe"
        )

    def test_a_cleared_value_says_so(self) -> None:
        self.assertEqual(
            self._rows({"subtitle": ""})["Texts / Greek / Subtitle"],
            ("(empty)", "Σύνοψη"),
        )

    def test_a_refusal_is_said_on_the_page(self) -> None:
        change = self._proposal(NAME, self._retitle())
        BlogPost.objects.filter(pk=self.post.pk).update(is_published=False)

        with translation.override("en"):
            proposal = read_proposal(REGISTRY.get(NAME), change.input)
            self.assertEqual(
                proposal.refusal,
                "This post is a draft, not a published post. A draft is "
                "changed without approval.",
            )


class RefusalTests(PublishedPostTestCase):
    def test_a_nested_text_is_named_by_its_labels(self) -> None:
        error = ValidationError(
            {"translations": {"el": {"title": ["Too long."]}}}
        )

        with translation.override("en"):
            message = refusal_text(error, UpdatePostInputSerializer().fields)

        self.assertEqual(message, "Texts / Greek / Title: Too long.")

    def test_a_stored_input_of_another_shape_still_opens(self) -> None:
        """A deploy may change an input while a proposal of the old shape
        waits."""
        with translation.override("en"):
            proposal = read_proposal(
                REGISTRY.get(NAME),
                {"post": self.post.pk, "translations": "old shape"},
            )

        self.assertIsNotNone(proposal.refusal)
        self.assertEqual(proposal.rows[-1][1], "old shape")


class CoverTests(PublishedPostTestCase):
    def _cover(self) -> Any:
        asset = MediaAssetFactory()
        asset.file.save("new.png", ContentFile(_png()))
        return asset

    def test_both_images_are_shown(self) -> None:
        self.post.image.save("old.png", ContentFile(_png()))
        asset = self._cover()
        change = self._proposal(NAME, {"post": self.post.pk, "cover": asset.pk})

        with translation.override("en"):
            rows = read_proposal(REGISTRY.get(NAME), change.input).rows
            cover = next(row for row in rows if str(row[0]) == "Cover")
        self.assertIn(f'src="{asset.file.url}"', str(cover[1]))
        self.assertIn(f'src="{self.post.image.url}"', str(cover[2]))

    def test_a_cover_changed_since_is_not_overwritten(self) -> None:
        change = self._proposal(
            NAME, {"post": self.post.pk, "cover": self._cover().pk}
        )
        post = BlogPost.objects.get(pk=self.post.pk)
        post.image.save("set-by-a-person.png", ContentFile(_png()))

        with self.assertRaises(APIException) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "proposal_stale")
        self.assertEqual(
            BlogPost.objects.get(pk=self.post.pk).image.name, post.image.name
        )

    def test_a_file_missing_from_the_library_is_said_not_crashed(
        self,
    ) -> None:
        asset = self._cover()
        change = self._proposal(NAME, {"post": self.post.pk, "cover": asset.pk})
        asset.file.storage.delete(asset.file.name)

        with translation.override("en"):
            with self.assertRaises(ValidationError) as raised:
                proposals.apply(change.pk, self.approver)
            message = refusal_text(
                raised.exception, UpdatePostInputSerializer().fields
            )

            self.assertEqual(
                message,
                "Cover: The image file is missing from the media library.",
            )


class LockTests(PublishedPostTestCase):
    def test_the_post_is_locked_while_it_is_compared_and_written(
        self,
    ) -> None:
        self.post.series = BlogSeriesFactory()
        self.post.save()
        change = self._proposal(NAME, self._retitle())

        with CaptureQueriesContext(connection) as queries:
            proposals.apply(change.pk, self.approver)

        locked = [
            table
            for query in queries.captured_queries
            if "FOR UPDATE" in query["sql"]
            for table in ("blog_blogseries", "blog_blogpost")
            if query["sql"].startswith(f'SELECT "{table}"')
        ]
        # What is compared, and again what is written; its series first, as
        # every save of a post takes them. The save then places the post in
        # the series it has locked already.
        self.assertEqual(
            locked,
            ["blog_blogseries", "blog_blogpost"] * 2 + ["blog_blogseries"],
        )
