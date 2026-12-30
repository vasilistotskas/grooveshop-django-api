import threading
from unittest.mock import patch

import psycopg
import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import (
    DEFAULT_DB_ALIAS,
    OperationalError,
    connection,
    connections,
    transaction,
)
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from blog.factories.author import BlogAuthorFactory
from blog.factories.comment import BlogCommentFactory
from blog.factories.post import BlogPostFactory
from blog.models.comment import BlogComment
from blog.models.post import BlogPost
from blog.tasks import notify_comment_liked_task
from blog.views.comment import BlogCommentViewSet
from tests.utils import TestURLFixerMixin
from tests.utils.concurrency import in_thread
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory

languages = [
    lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
]
default_language = settings.PARLER_DEFAULT_LANGUAGE_CODE
User = get_user_model()


class BlogCommentViewSetTestCase(TestURLFixerMixin, APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = UserAccountFactory()
        cls.author = BlogAuthorFactory(user=cls.user)
        cls.post = BlogPostFactory(
            author=cls.author,
            num_tags=0,
            num_comments=0,
        )
        cls.comment = BlogCommentFactory(
            approved=True, user=cls.user, post=cls.post
        )

    def get_comment_detail_url(self, pk):
        return reverse("blog-comment-detail", args=[pk])

    def get_comment_list_url(self):
        return reverse("blog-comment-list")

    def test_list(self):
        url = self.get_comment_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("results", response.data)
        self.assertIn("count", response.data)
        if "links" in response.data:
            self.assertIn("next", response.data["links"])
            self.assertIn("previous", response.data["links"])
        else:
            self.assertIn("next", response.data)
            self.assertIn("previous", response.data)

        self.assertGreaterEqual(len(response.data["results"]), 1)

        first_result = response.data["results"][0]
        expected_basic_fields = {
            "id",
            "translations",
            "user",
            "content_preview",
            "is_reply",
            "parent",
            "has_replies",
            "approved",
            "is_edited",
            "likes_count",
            "replies_count",
            "user_has_liked",
            "created_at",
            "updated_at",
            "uuid",
        }
        self.assertTrue(
            expected_basic_fields.issubset(set(first_result.keys()))
        )

    def test_list_uses_correct_serializer(self):
        url = self.get_comment_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        first_result = response.data["results"][0]
        expected_fields = {
            "id",
            "translations",
            "user",
            "content_preview",
            "is_reply",
            "parent",
            "has_replies",
            "approved",
            "is_edited",
            "likes_count",
            "replies_count",
            "user_has_liked",
            "created_at",
            "updated_at",
            "uuid",
        }
        self.assertTrue(expected_fields.issubset(set(first_result.keys())))

    def test_retrieve_valid(self):
        url = self.get_comment_detail_url(self.comment.id)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        expected_fields = {
            "id",
            "translations",
            "user",
            "content_preview",
            "is_reply",
            "parent",
            "has_replies",
            "approved",
            "is_edited",
            "likes_count",
            "replies_count",
            "user_has_liked",
            "created_at",
            "updated_at",
            "uuid",
            "post",
            "parent_comment",
            "children_comments",
            "ancestors_path",
            "tree_position",
        }
        self.assertTrue(expected_fields.issubset(set(response.data.keys())))

    def test_retrieve_uses_correct_serializer(self):
        url = self.get_comment_detail_url(self.comment.id)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        detail_only_fields = {
            "post",
            "parent_comment",
            "children_comments",
            "ancestors_path",
            "tree_position",
        }
        response_fields = set(response.data.keys())

        for field in detail_only_fields:
            self.assertIn(
                field,
                response_fields,
                f"Detail field '{field}' should be present in detail response",
            )

    def test_retrieve_invalid(self):
        invalid_comment_id = 9999
        url = self.get_comment_detail_url(invalid_comment_id)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_create_valid(self):
        self.client.force_authenticate(user=self.user)
        payload = {
            "post": self.post.id,
            "translations": {},
        }

        for language in languages:
            language_code = language
            translation_payload = {
                "content": f"New Comment Content in {language_code}",
            }
            payload["translations"][language_code] = translation_payload

        url = self.get_comment_list_url()
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        expected_fields = {
            "id",
            "translations",
            "user",
            "content_preview",
            "is_reply",
            "parent",
            "has_replies",
            "approved",
            "is_edited",
            "likes_count",
            "replies_count",
            "user_has_liked",
            "created_at",
            "updated_at",
            "uuid",
            "post",
            "parent_comment",
            "children_comments",
            "ancestors_path",
            "tree_position",
        }
        self.assertTrue(expected_fields.issubset(set(response.data.keys())))

    def test_create_invalid(self):
        self.client.force_authenticate(user=self.user)
        payload = {
            "post": "invalid_post_id",
            "translations": {
                "invalid_lang_code": {
                    "content": "Translation for invalid language code",
                }
            },
        }

        url = self.get_comment_list_url()
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_valid(self):
        self.client.force_authenticate(user=self.user)
        payload = {
            "post": self.post.id,
            "translations": {},
        }

        for language in languages:
            language_code = language
            translation_payload = {
                "content": f"Updated Comment Content in {language_code}",
            }
            payload["translations"][language_code] = translation_payload

        url = self.get_comment_detail_url(self.comment.id)
        response = self.client.put(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        expected_fields = {
            "id",
            "translations",
            "user",
            "content_preview",
            "is_reply",
            "parent",
            "has_replies",
            "approved",
            "is_edited",
            "likes_count",
            "replies_count",
            "user_has_liked",
            "created_at",
            "updated_at",
            "uuid",
            "post",
            "parent_comment",
            "children_comments",
            "ancestors_path",
            "tree_position",
        }
        self.assertTrue(expected_fields.issubset(set(response.data.keys())))

    def test_update_invalid(self):
        self.client.force_authenticate(user=self.user)
        payload = {
            "post": "invalid_post_id",
            "translations": {
                "invalid_lang_code": {
                    "content": "Translation for invalid language code",
                },
            },
        }

        url = self.get_comment_detail_url(self.comment.id)
        response = self.client.put(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_partial_update_valid(self):
        self.client.force_authenticate(user=self.user)
        payload = {
            "translations": {
                default_language: {
                    "content": "Partially Updated Comment Content"
                }
            }
        }

        url = self.get_comment_detail_url(self.comment.id)
        response = self.client.patch(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        expected_fields = {
            "id",
            "translations",
            "user",
            "content_preview",
            "is_reply",
            "parent",
            "has_replies",
            "approved",
            "is_edited",
            "likes_count",
            "replies_count",
            "user_has_liked",
            "created_at",
            "updated_at",
            "uuid",
            "post",
            "parent_comment",
            "children_comments",
            "ancestors_path",
            "tree_position",
        }
        self.assertTrue(expected_fields.issubset(set(response.data.keys())))

    def test_partial_update_invalid(self):
        self.client.force_authenticate(user=self.user)
        payload = {
            "post": "invalid_post_id",
            "translations": {default_language: {"content": "Test Comment"}},
        }

        url = self.get_comment_detail_url(self.comment.id)
        response = self.client.patch(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_destroy_valid(self):
        self.client.force_authenticate(user=self.user)
        comment_to_delete = BlogCommentFactory(
            approved=True, user=self.user, post=self.post
        )

        url = self.get_comment_detail_url(comment_to_delete.id)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        self.assertFalse(
            BlogComment.objects.filter(id=comment_to_delete.id).exists()
        )

    def test_destroy_invalid(self):
        self.client.force_authenticate(user=self.user)
        invalid_comment_id = 9999

        url = self.get_comment_detail_url(invalid_comment_id)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_replies_action(self):
        BlogCommentFactory(
            approved=True,
            user=self.user,
            post=self.post,
            parent=self.comment,
        )

        url = reverse("blog-comment-replies", args=[self.comment.id])
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("results", response.data)
        self.assertIn("count", response.data)

        self.assertGreaterEqual(len(response.data["results"]), 0)

    def test_thread_action(self):
        reply = BlogCommentFactory(
            approved=True,
            user=self.user,
            post=self.post,
            parent=self.comment,
        )
        BlogCommentFactory(
            approved=True, user=self.user, post=self.post, parent=reply
        )

        url = reverse("blog-comment-thread", args=[reply.id])
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("results", response.data)
        self.assertIn("count", response.data)

    def _like_url(self):
        return reverse("blog-comment-like", args=[self.comment.pk])

    def _assert_likes(self, response, liked, *users):
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {"likesCount": len(users), "userHasLiked": liked},
        )
        self.assertCountEqual(
            self.comment.likes.values_list("pk", flat=True),
            [user.pk for user in users],
        )

    def test_explicit_like_and_unlike(self):
        reader = UserAccountFactory()
        self.client.force_authenticate(user=reader)
        url = self._like_url()

        with patch("blog.signals.dispatch_on_commit") as dispatch:
            self._assert_likes(self.client.put(url), True, reader)
            dispatch.assert_called_once_with(
                notify_comment_liked_task,
                kwargs={
                    "comment_id": self.comment.pk,
                    "liker_user_ids": [reader.pk],
                    "blog_post_url": f"{self.post.storefront_path}#blog-post-comments",
                    "comment_owner_id": self.user.pk,
                },
            )
            dispatch.reset_mock()
            self._assert_likes(self.client.delete(url), False)
            dispatch.assert_not_called()

    def test_explicit_like_replays_write_nothing(self):
        self.client.force_authenticate(user=self.user)
        url = self._like_url()
        self.comment.likes.add(self.user)
        # A replayed add writes no row and its signal carries no pk, so the
        # hook the like guard skips is what tells a replay from a change.
        with (
            patch("blog.signals.dispatch_on_commit") as effect,
            patch.object(BlogCommentViewSet, "like_changed") as changed,
        ):
            with CaptureQueriesContext(connection) as queries:
                self._assert_likes(self.client.put(url), True, self.user)
            self._assert_no_like_writes(queries)
            changed.assert_not_called()
            self.comment.likes.remove(self.user)
            with CaptureQueriesContext(connection) as queries:
                self._assert_likes(self.client.delete(url), False)
            self._assert_no_like_writes(queries)
            changed.assert_not_called()
            effect.assert_not_called()

    def _assert_no_like_writes(self, queries):
        self.assertEqual(
            [
                q["sql"]
                for q in queries
                if q["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
                and self.comment._meta.db_table in q["sql"]
            ],
            [],
        )

    def test_explicit_like_preserves_another_account(self):
        reader = UserAccountFactory()
        self.comment.likes.add(self.user)
        self.client.force_authenticate(user=reader)
        url = self._like_url()
        self._assert_likes(self.client.put(url), True, reader, self.user)
        self._assert_likes(self.client.delete(url), False, self.user)

    def _assert_like_refused(self, expected_status, code, detail):
        url = self._like_url()
        for method in (self.client.put, self.client.delete):
            with self.subTest(method=method.__name__):
                with CaptureQueriesContext(connection) as queries:
                    response = method(url, HTTP_ACCEPT_LANGUAGE="en")
                self._assert_no_like_writes(queries)
                self.assertEqual(response.status_code, expected_status)
                self.assertEqual(
                    response.json(), {"detail": detail, "code": code}
                )
                self.assertEqual(list(self.comment.likes.all()), [])

    def test_explicit_like_requires_authentication(self):
        self._assert_like_refused(
            status.HTTP_401_UNAUTHORIZED,
            "not_authenticated",
            "Authentication credentials were not provided.",
        )

    def test_explicit_like_hides_draft(self):
        self.client.force_authenticate(user=self.user)
        BlogPost.objects.filter(pk=self.post.pk).update(is_published=False)
        self._assert_like_refused(
            status.HTTP_404_NOT_FOUND,
            "not_found",
            "No BlogComment matches the given query.",
        )

    def test_explicit_like_blog_disabled(self):
        self.client.force_authenticate(user=self.user)
        tenant = store_tenant("likes_off", blog_enabled=False)
        with patch.object(connections[DEFAULT_DB_ALIAS], "tenant", tenant):
            self._assert_like_refused(
                status.HTTP_404_NOT_FOUND, "not_found", "Not found."
            )

    def test_explicit_like_unapproved(self):
        self.client.force_authenticate(user=self.user)
        BlogComment.objects.filter(pk=self.comment.pk).update(approved=False)
        self._assert_like_refused(
            status.HTTP_404_NOT_FOUND,
            "not_found",
            "No BlogComment matches the given query.",
        )

    def test_explicit_like_comments_disabled(self):
        self.client.force_authenticate(user=self.user)
        with patch(
            "extra_settings.models.Setting.get",
            side_effect=lambda key, default=None: (
                False if key == "BLOG_COMMENTS_ENABLED" else default
            ),
        ):
            self._assert_like_refused(
                status.HTTP_404_NOT_FOUND, "not_found", "Not found."
            )

    def test_update_likes_action_authenticated(self):
        self.client.force_authenticate(user=self.user)
        url = reverse("blog-comment-update_likes", args=[self.comment.id])
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("action", response.data)
        self.assertIn(response.data["action"], ["liked", "unliked"])

    def test_update_likes_action_unauthenticated(self):
        url = reverse("blog-comment-update_likes", args=[self.comment.id])
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_update_likes_action_non_owner_can_like(self):
        # Liking is for other users' comments: a non-owner must be able to
        # like a comment they did not write (previously blocked by an
        # owner-only permission).
        other_user = UserAccountFactory()
        self.client.force_authenticate(user=other_user)
        url = reverse("blog-comment-update_likes", args=[self.comment.id])

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["action"], "liked")
        self.assertTrue(self.comment.likes.filter(id=other_user.id).exists())

    def test_post_action(self):
        url = reverse("blog-comment-post", args=[self.comment.id])
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(response.data["id"], self.post.id)
        self.assertEqual(response.data["slug"], self.post.slug)

    def test_liked_comments_action_authenticated(self):
        self.client.force_authenticate(user=self.user)
        payload = {"comment_ids": [self.comment.id]}

        url = reverse("blog-comment-liked_comments")
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("liked_comment_ids", response.data)
        self.assertIsInstance(response.data["liked_comment_ids"], list)

    def test_liked_comments_action_invalid_data(self):
        self.client.force_authenticate(user=self.user)
        payload = {"invalid_field": "test"}

        url = reverse("blog-comment-liked_comments")
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_my_comments_action_authenticated(self):
        self.client.force_authenticate(user=self.user)
        url = reverse("blog-comment-my-comments")
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("results", response.data)
        self.assertIn("count", response.data)

    def test_my_comments_action_unauthenticated(self):
        url = reverse("blog-comment-my-comments")
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_filtering_functionality(self):
        url = self.get_comment_list_url()
        response = self.client.get(url, {"post": self.post.id})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        for _comment_data in response.data["results"]:
            pass

    def test_ordering_functionality(self):
        url = self.get_comment_list_url()
        response = self.client.get(url, {"ordering": "created_at"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("results", response.data)

    def test_search_functionality(self):
        url = self.get_comment_list_url()
        response = self.client.get(url, {"search": "test"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("results", response.data)

    def test_create_reply_valid(self):
        self.client.force_authenticate(user=self.user)
        payload = {
            "post": self.post.id,
            "parent": self.comment.id,
            "translations": {
                default_language: {"content": "This is a reply to the comment"}
            },
        }

        url = self.get_comment_list_url()
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertEqual(response.data["parent_comment"]["id"], self.comment.id)

    def test_create_reply_invalid_parent(self):
        self.client.force_authenticate(user=self.user)

        other_post = BlogPostFactory(author=self.author)
        other_comment = BlogCommentFactory(
            approved=True, user=self.user, post=other_post
        )

        payload = {
            "post": self.post.id,
            "parent": other_comment.id,
            "translations": {default_language: {"content": "This should fail"}},
        }

        url = self.get_comment_list_url()
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@pytest.mark.django_db(transaction=True)
def test_concurrent_comment_puts_notify_once():
    owner = UserAccountFactory()
    reader = UserAccountFactory()
    post = BlogPostFactory(num_tags=0, num_comments=0)
    comment = BlogCommentFactory(approved=True, user=owner, post=post)
    url = reverse("blog-comment-like", args=[comment.pk])
    failures = []

    def put():
        client = APIClient()
        client.force_authenticate(user=reader)
        response = client.put(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"likesCount": 1, "userHasLiked": True}

    with patch("blog.signals.dispatch_on_commit") as dispatch:
        # Keep the first insert uncommitted until the second PUT is waiting.
        with transaction.atomic():
            put()
            second = in_thread(put, failures)
            blocked = second.blocked_within(timeout=10)
        second.finish(timeout=10)
        assert failures == []
        assert blocked
        dispatch.assert_called_once_with(
            notify_comment_liked_task,
            kwargs={
                "comment_id": comment.pk,
                "liker_user_ids": [reader.pk],
                "blog_post_url": f"{post.storefront_path}#blog-post-comments",
                "comment_owner_id": owner.pk,
            },
        )
    assert list(comment.likes.all()) == [reader]


@pytest.mark.django_db(transaction=True)
def test_a_toggle_waits_for_a_like_of_the_same_comment():
    owner = UserAccountFactory()
    reader = UserAccountFactory()
    post = BlogPostFactory(num_tags=0, num_comments=0)
    comment = BlogCommentFactory(approved=True, user=owner, post=post)
    failures = []

    def client():
        api = APIClient()
        api.force_authenticate(user=reader)
        return api

    def toggle():
        response = client().post(
            reverse("blog-comment-update_likes", args=[comment.pk])
        )
        assert response.status_code == status.HTTP_200_OK

    with patch("blog.signals.dispatch_on_commit") as dispatch:
        # The like stays uncommitted until the toggle is waiting on it.
        with transaction.atomic():
            response = client().put(
                reverse("blog-comment-like", args=[comment.pk])
            )
            assert response.status_code == status.HTTP_200_OK
            second = in_thread(toggle, failures)
            blocked = second.blocked_within(timeout=10)
        second.finish(timeout=10)
        assert failures == []
        assert blocked
        dispatch.assert_called_once_with(
            notify_comment_liked_task,
            kwargs={
                "comment_id": comment.pk,
                "liker_user_ids": [reader.pk],
                "blog_post_url": f"{post.storefront_path}#blog-post-comments",
                "comment_owner_id": owner.pk,
            },
        )
    assert list(comment.likes.all()) == []


#: PostgreSQL's ``lock_not_available``: what ``NOWAIT`` answers.
LOCK_NOT_AVAILABLE = "55P03"
WAIT = 10


@pytest.mark.django_db(transaction=True)
def test_a_comment_committed_after_the_lock_query_is_locked_when_liked():
    # The like's lock query runs while the comment is still uncommitted, so
    # it matches no row; the comment commits before the like reads it. The
    # like must still hold the comment's row lock while it changes it, or a
    # second like in the same window adds it and notifies the owner again.
    owner = UserAccountFactory()
    reader = UserAccountFactory()
    post = BlogPostFactory(num_tags=0, num_comments=0)
    created, commit, committed = (threading.Event() for _ in range(3))
    comments: list[BlogComment] = []
    writer_failures: list[BaseException] = []
    probes: list[BaseException] = []

    def write_the_comment() -> None:
        with transaction.atomic():
            comments.append(
                BlogCommentFactory(approved=True, user=owner, post=post)
            )
            created.set()
            commit.wait(WAIT)
        committed.set()

    read = BlogCommentViewSet.get_object

    def read_once_it_committed(self):
        if not commit.is_set():
            commit.set()
            assert committed.wait(WAIT)
        return read(self)

    def take_the_row() -> None:
        with transaction.atomic():
            rows = BlogComment._base_manager.select_for_update(
                no_key=True, nowait=True
            ).filter(pk=comments[0].pk)
            list(rows.values_list("pk", flat=True))

    def probe_the_lock(self, target) -> None:
        in_thread(take_the_row, probes).finish(WAIT)

    writer = in_thread(write_the_comment, writer_failures)
    assert created.wait(WAIT)
    client = APIClient()
    client.force_authenticate(user=reader)
    with (
        patch("blog.signals.dispatch_on_commit"),
        patch.object(BlogCommentViewSet, "get_object", read_once_it_committed),
        patch.object(BlogCommentViewSet, "like_changed", probe_the_lock),
    ):
        response = client.put(
            reverse("blog-comment-like", args=[comments[0].pk])
        )
    commit.set()
    writer.finish(WAIT)

    assert writer_failures == []
    assert response.status_code == status.HTTP_200_OK
    assert [type(probe) for probe in probes] == [OperationalError]
    assert isinstance(probes[0].__cause__, psycopg.Error)
    assert probes[0].__cause__.sqlstate == LOCK_NOT_AVAILABLE
    assert list(comments[0].likes.all()) == [reader]
