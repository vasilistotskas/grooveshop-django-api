"""Comment moderation is the store's own switch
(``BLOG_COMMENTS_MODERATION_ENABLED``, off by default).

The rules under test:

* off, a comment or a reply is published at once; on, it waits and no
  reader but its author's own list sees it;
* on, the owner changing the text, post or parent of an approved comment
  sends it back to waiting; an update that changes nothing, and a staff
  edit, leave it alone;
* off, a comment that already waits stays waiting when edited;
* one staff email per comment that starts waiting, behind the store's
  ``ops.comment_pending`` switch.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.conf import settings
from django.core import mail
from django.db import transaction
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from blog.emails import alert_post_title
from blog.factories.author import BlogAuthorFactory
from blog.factories.post import BlogPostFactory
from blog.models.comment import BlogComment
from blog.serializers.comment import BlogCommentDetailSerializer
from blog.tasks import send_comment_pending_alert
from emails.models import EmailSwitch
from tenant.enum import TenantMembershipRole
from tests.utils.concurrency import in_thread
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

LANGUAGE = settings.PARLER_DEFAULT_LANGUAGE_CODE
OPERATORS = "ops@example.com"
MODERATION = "BLOG_COMMENTS_MODERATION_ENABLED"


@pytest.fixture(autouse=True)
def _operators(open_email_gates):
    with patch(
        "emails.recipients.store_operator_addresses",
        return_value=[OPERATORS],
    ):
        yield


@pytest.fixture
def moderated():
    switch_store_settings(**{MODERATION: True})


@pytest.fixture
def owner():
    return UserAccountFactory(
        num_addresses=0,
        is_superuser=False,
        first_name="Maria",
        last_name="Papadopoulou",
    )


@pytest.fixture
def post(owner):
    return BlogPostFactory(
        author=BlogAuthorFactory(user=owner), num_tags=0, num_comments=0
    )


@pytest.fixture
def api(owner):
    client = APIClient()
    client.force_authenticate(user=owner)
    return client


@pytest.fixture
def reader():
    return APIClient()


@pytest.fixture
def staff_api():
    tenant = store_tenant("comment_staff")
    previous = bind_store_tenant(tenant)
    try:
        client = APIClient()
        client.force_authenticate(
            user=store_staff(tenant, role=TenantMembershipRole.STAFF)
        )
        yield client
    finally:
        unbind_store_tenant(previous)


def _comment(owner, post, *, approved, parent=None, text="Fine"):
    comment = BlogComment(
        user=owner, post=post, parent=parent, approved=approved
    )
    comment.set_current_language(LANGUAGE)
    comment.content = text
    comment.save()
    return comment


def _translations(text):
    return {"translations": {LANGUAGE: {"content": text}}}


def _create(client, post, text="Nice article", parent=None):
    response = client.post(
        reverse("blog-comment-list"),
        data={
            "post": post.pk,
            **({"parent": parent.pk} if parent else {}),
            **_translations(text),
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    return response.data


def _patch(client, comment, **payload):
    response = client.patch(
        reverse("blog-comment-detail", args=[comment.pk]),
        data=payload,
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    return response.data


def _approved(comment_id):
    return BlogComment.objects.get(pk=comment_id).approved


def _alerts():
    return [m for m in mail.outbox if m.to == [OPERATORS]]


def _ids(response):
    assert response.status_code == status.HTTP_200_OK, response.data
    return [row["id"] for row in response.data["results"]]


class TestModerationOff:
    def test_a_comment_and_a_reply_are_published_at_once(
        self, api, owner, post
    ):
        comment = _create(api, post)
        reply = _create(
            api, post, "Me too", BlogComment.objects.get(pk=comment["id"])
        )

        assert comment["approved"] is True
        assert reply["approved"] is True
        assert _alerts() == []

    def test_an_edit_keeps_a_published_comment_published(
        self, api, owner, post
    ):
        comment = _comment(owner, post, approved=True)

        data = _patch(api, comment, **_translations("Changed"))

        assert data["approved"] is True
        assert _alerts() == []


class TestModerationOn:
    pytestmark = pytest.mark.usefixtures("moderated")

    def test_a_new_comment_waits_and_only_its_author_lists_it(
        self, api, reader, owner, post
    ):
        data = _create(api, post)

        assert data["approved"] is False
        pk = data["id"]
        assert _ids(reader.get(reverse("blog-comment-list"))) == []
        assert (
            _ids(reader.get(reverse("blog-post-comments", args=[post.pk])))
            == []
        )
        assert (
            reader.get(reverse("blog-comment-detail", args=[pk])).status_code
            == status.HTTP_404_NOT_FOUND
        )
        [mine] = api.get(reverse("blog-comment-my-comments")).data["results"]
        assert (mine["id"], mine["approved"]) == (pk, False)
        assert (
            reader.get(reverse("blog-post-detail", args=[post.pk])).data[
                "comments_count"
            ]
            == 0
        )

    def test_a_waiting_reply_is_not_shown_or_counted(
        self, api, reader, owner, post
    ):
        parent = _comment(owner, post, approved=True)

        data = _create(api, post, "Me too", parent)

        assert data["approved"] is False
        detail = reader.get(
            reverse("blog-comment-detail", args=[parent.pk])
        ).data
        assert detail["children_comments"] == []
        assert detail["has_replies"] is False
        assert detail["replies_count"] == 0
        assert detail["tree_position"]["approved_descendants_count"] == 0
        assert (
            _ids(reader.get(reverse("blog-comment-replies", args=[parent.pk])))
            == []
        )
        assert _ids(
            reader.get(reverse("blog-comment-thread", args=[parent.pk]))
        ) == [parent.pk]

    @pytest.mark.parametrize("change", ["text", "post", "parent"])
    def test_an_owner_change_sends_an_approved_comment_back_to_waiting(
        self, api, owner, post, change
    ):
        comment = _comment(owner, post, approved=True)
        other = BlogPostFactory(author=post.author, num_tags=0, num_comments=0)
        parent = _comment(owner, post, approved=True)
        payload = {
            "text": _translations("Changed"),
            "post": {"post": other.pk},
            "parent": {"parent": parent.pk},
        }[change]

        data = _patch(api, comment, **payload)

        assert data["approved"] is False
        assert _approved(comment.pk) is False
        assert len(_alerts()) == 1

    def test_a_second_change_of_a_waiting_comment_sends_no_second_mail(
        self, api, owner, post
    ):
        comment = _comment(owner, post, approved=True)

        _patch(api, comment, **_translations("Changed"))
        _patch(api, comment, **_translations("Changed again"))

        assert _approved(comment.pk) is False
        assert len(_alerts()) == 1

    def test_its_author_opens_edits_and_deletes_a_waiting_comment(
        self, api, post
    ):
        pk = _create(api, post)["id"]
        url = reverse("blog-comment-detail", args=[pk])

        opened = api.get(url)
        edited = api.patch(url, data=_translations("Better"), format="json")
        deleted = api.delete(url)

        assert opened.status_code == status.HTTP_200_OK
        assert opened.data["approved"] is False
        assert edited.status_code == status.HTTP_200_OK
        assert edited.data["approved"] is False
        assert deleted.status_code == status.HTTP_204_NO_CONTENT
        assert not BlogComment.objects.filter(pk=pk).exists()

    def test_a_waiting_comment_with_others_replies_is_not_deleted_by_its_author(
        self, api, staff_api, owner, post
    ):
        parent = _comment(owner, post, approved=False)
        other = UserAccountFactory(num_addresses=0)
        reply = _comment(other, post, approved=True, parent=parent)
        url = reverse("blog-comment-detail", args=[parent.pk])

        refused = api.delete(url)

        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert refused.data["code"] == "comment_has_replies"
        assert BlogComment.objects.filter(pk=reply.pk).exists()
        assert staff_api.delete(url).status_code == status.HTTP_204_NO_CONTENT

    def test_an_approved_comment_with_others_replies_is_deleted_by_its_author(
        self, api, owner, post
    ):
        parent = _comment(owner, post, approved=True)
        other = UserAccountFactory(num_addresses=0)
        _comment(other, post, approved=True, parent=parent)

        response = api.delete(reverse("blog-comment-detail", args=[parent.pk]))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not BlogComment.objects.filter(pk=parent.pk).exists()

    def test_others_reply_below_the_authors_own_keeps_a_waiting_comment(
        self, api, owner, post
    ):
        parent = _comment(owner, post, approved=False)
        own = _comment(owner, post, approved=True, parent=parent)
        other = UserAccountFactory(num_addresses=0)
        deeper = _comment(other, post, approved=True, parent=own)

        refused = api.delete(reverse("blog-comment-detail", args=[parent.pk]))

        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert refused.data["code"] == "comment_has_replies"
        assert BlogComment.objects.filter(pk=deeper.pk).exists()

    def test_a_waiting_comment_with_only_the_authors_replies_is_deleted(
        self, api, owner, post
    ):
        parent = _comment(owner, post, approved=False)
        reply = _comment(owner, post, approved=True, parent=parent)

        response = api.delete(reverse("blog-comment-detail", args=[parent.pk]))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not BlogComment.objects.filter(pk=reply.pk).exists()

    @pytest.mark.parametrize(
        ("method", "for_a_visitor"),
        [
            ("get", status.HTTP_404_NOT_FOUND),
            ("patch", status.HTTP_401_UNAUTHORIZED),
            ("delete", status.HTTP_401_UNAUTHORIZED),
        ],
    )
    def test_nobody_else_reaches_a_waiting_comment(
        self, owner, post, method, for_a_visitor
    ):
        comment = _comment(owner, post, approved=False)
        # A comment whose author is gone is nobody's, a visitor's included.
        orphan = _comment(None, post, approved=False)
        other = APIClient()
        other.force_authenticate(user=UserAccountFactory(num_addresses=0))

        as_another = getattr(other, method)(
            reverse("blog-comment-detail", args=[comment.pk])
        )
        as_a_visitor = getattr(APIClient(), method)(
            reverse("blog-comment-detail", args=[orphan.pk])
        )

        assert as_another.status_code == status.HTTP_404_NOT_FOUND
        assert as_a_visitor.status_code == for_a_visitor

    def test_an_update_that_changes_nothing_changes_nothing(
        self, api, owner, post
    ):
        comment = _comment(owner, post, approved=True)

        data = _patch(
            api,
            comment,
            post=post.pk,
            parent=None,
            **_translations("Fine"),
        )

        assert data["approved"] is True
        assert _alerts() == []

    def test_a_staff_edit_keeps_it_published(self, staff_api, owner, post):
        comment = _comment(owner, post, approved=True)

        data = _patch(staff_api, comment, **_translations("Moderated"))

        assert data["approved"] is True
        assert _alerts() == []

    def test_a_parent_edited_while_its_reply_is_read_is_not_quoted(
        self, reader, owner, post
    ):
        parent = _comment(owner, post, approved=True)
        reply = _comment(owner, post, approved=True, parent=parent)
        preview = BlogCommentDetailSerializer.get_content_preview

        def edited_before_the_text_is_read(serializer, obj):
            if obj.pk == parent.pk:
                # The owner's edit commits after the reply and its parent
                # were loaded: new text, waiting for approval.
                BlogComment.objects.filter(pk=parent.pk).update(approved=False)
                parent.translations.model.objects.filter(
                    master_id=parent.pk
                ).update(content="Unread text")
            return preview(serializer, obj)

        with patch.object(
            BlogCommentDetailSerializer,
            "get_content_preview",
            edited_before_the_text_is_read,
        ):
            data = reader.get(
                reverse("blog-comment-detail", args=[reply.pk])
            ).data

        assert data["parent_comment"] is None

    def test_a_reply_does_not_quote_its_waiting_parent(
        self, api, reader, staff_api, owner, post
    ):
        parent = _comment(owner, post, approved=True)
        reply = _comment(owner, post, approved=True, parent=parent)
        _patch(api, parent, **_translations("Unread text"))
        url = reverse("blog-comment-detail", args=[reply.pk])

        assert reader.get(url).data["parent_comment"] is None
        assert (
            staff_api.get(url).data["parent_comment"]["content_preview"]
            == "Unread text"
        )


@pytest.mark.django_db(transaction=True)
def test_two_overlapping_edits_email_the_staff_once(moderated, owner, post):
    comment = _comment(owner, post, approved=True)
    url = reverse("blog-comment-detail", args=[comment.pk])
    answers, failures = [], []

    def edit(text):
        client = APIClient()
        client.force_authenticate(user=owner)
        response = client.patch(url, data=_translations(text), format="json")
        answers.append(response.status_code)

    # The first edit stays uncommitted until the second is waiting on it.
    with transaction.atomic():
        edit("First change")
        second = in_thread(lambda: edit("Second change"), failures)
        blocked = second.blocked_within(timeout=10)
    second.finish(timeout=10)

    assert failures == []
    assert blocked
    # The second reads the comment already waiting, and sends no second mail.
    assert answers == [status.HTTP_200_OK, status.HTTP_200_OK]
    assert _approved(comment.pk) is False
    assert len(_alerts()) == 1


class TestTurningModerationOff:
    def test_a_waiting_comment_stays_waiting_when_edited(
        self, api, owner, post
    ):
        comment = _comment(owner, post, approved=False)

        data = _patch(api, comment, **_translations("Changed"))

        assert data["approved"] is False
        assert _approved(comment.pk) is False


class TestTheStaffEmail:
    def test_it_names_the_post_the_commenter_and_the_admin_page(
        self, owner, post
    ):
        comment = _comment(owner, post, approved=False, text="word " * 400)

        result = send_comment_pending_alert.run(
            comment.pk, alert_post_title(comment)
        )

        assert result == {"status": "sent", "comment_id": comment.pk}
        [message] = mail.outbox
        title = post.safe_translation_getter(
            "title", language_code=settings.LANGUAGE_CODE, any_language=True
        )
        assert title in message.subject
        assert "Maria P." in message.body
        assert (
            reverse("admin:blog_blogcomment_change", args=[comment.pk]).split(
                "/admin/"
            )[1]
            in message.body
        )
        assert owner.email not in message.body
        assert len(message.body) < 1500

    def test_a_retry_after_the_post_is_retitled_sends_no_second_mail(
        self, owner, post
    ):
        comment = _comment(owner, post, approved=False)
        dispatch = {
            "args": [comment.pk, alert_post_title(comment)],
            "task_id": "comment-alert-retry",
        }
        send_comment_pending_alert.apply(**dispatch).get()
        for code, _name in settings.LANGUAGES:
            post.set_current_language(code)
            post.title = "Retitled"
            post.save()

        send_comment_pending_alert.apply(**dispatch).get()

        assert len(_alerts()) == 1

    def test_an_approved_comment_is_skipped(self, owner, post):
        comment = _comment(owner, post, approved=True)

        assert send_comment_pending_alert.run(comment.pk, "Title") == {
            "status": "skipped",
            "reason": "not_waiting",
        }
        assert mail.outbox == []

    def test_a_store_that_switched_it_off_sends_nothing(
        self, api, owner, post, moderated
    ):
        EmailSwitch.objects.create(type_key="ops.comment_pending")

        _create(api, post)

        assert mail.outbox == []
