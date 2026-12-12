"""A post goes live only with an author and a category.

The storefront parses both as required on every post it lists (the list
shape's ``author`` and ``category`` are integers, the detail's are
objects), so a published post without either answers a 422 for the blog.
Every path that publishes a post saves it, so ``BlogPost.save`` is the one
place that refuses (``refuse_publication_without_author_or_category``);
the admin form, the bulk action and the staff API each say so in their
own way, and each is proved here.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.messages import WARNING
from django.core.exceptions import ValidationError
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from blog.admin import BlogPostAdmin
from blog.factories.author import BlogAuthorFactory
from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory
from blog.models import BlogPost
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

MISSING = pytest.mark.parametrize(
    ("lacks", "field"),
    [
        ({"author": None}, "author"),
        ({"category": None}, "category"),
    ],
    ids=["no-author", "no-category"],
)


def _draft(**fields) -> BlogPost:
    return BlogPostFactory.create(
        is_published=False, published_at=None, **fields
    )


class TestTheModel:
    @MISSING
    def test_a_post_without_it_cannot_be_published(self, lacks, field):
        post = _draft(**lacks)

        post.is_published = True
        with pytest.raises(ValidationError) as refused:
            post.save()

        assert field in refused.value.message_dict
        assert not BlogPost.objects.get(pk=post.pk).is_published

    @MISSING
    def test_nor_created_published(self, lacks, field):
        with pytest.raises(ValidationError):
            BlogPostFactory(is_published=True, **lacks)

        assert not BlogPost.objects.exists()

    @MISSING
    def test_nor_scheduled(self, lacks, field):
        post = _draft(**lacks)

        post.is_published = True
        post.published_at = timezone.now() + timedelta(days=2)
        with pytest.raises(ValidationError):
            post.save()

    def test_a_draft_may_lack_both(self):
        post = _draft(author=None, category=None)

        assert post.pk
        assert not post.is_published

    def test_a_complete_post_is_published(self):
        post = _draft()

        post.is_published = True
        post.save()

        assert BlogPost.objects.published().filter(pk=post.pk).exists()

    @MISSING
    def test_a_live_post_that_lost_it_can_still_be_saved(self, lacks, field):
        """A deleted author leaves live posts behind; a like or an edit
        that keeps one live must not fail because of it."""
        post = BlogPostFactory(is_published=True)
        BlogPost.objects.filter(pk=post.pk).update(**lacks)
        post.refresh_from_db()

        post.featured = not post.featured
        post.save()

        assert BlogPost.objects.get(pk=post.pk).is_published

    @MISSING
    def test_unpublishing_is_never_refused(self, lacks, field):
        post = BlogPostFactory(is_published=True)
        BlogPost.objects.filter(pk=post.pk).update(**lacks)
        post.refresh_from_db()

        post.is_published = False
        post.save()

        assert not BlogPost.objects.get(pk=post.pk).is_published


class TestTheBulkAction:
    def _run(self, queryset):
        admin = BlogPostAdmin(BlogPost, AdminSite())
        request = RequestFactory().post("/admin/")
        request.user = UserAccountFactory(admin=True)
        sent: list[tuple[str, int | None]] = []
        admin.message_user = lambda request, message, level=None: sent.append(
            (str(message), level)
        )
        admin.publish_posts(request, queryset)
        return sent

    def test_it_leaves_incomplete_drafts_and_says_so(self):
        complete = _draft()
        no_author = _draft(author=None)
        no_category = _draft(category=None)

        sent = self._run(BlogPost.objects.all())

        assert BlogPost.objects.get(pk=complete.pk).is_published
        assert not BlogPost.objects.get(pk=no_author.pk).is_published
        assert not BlogPost.objects.get(pk=no_category.pk).is_published
        warning = (
            "2 posts have no author or no category and were left as drafts. "
            "Open each one and set them first."
        )
        assert (warning, WARNING) in sent
        assert ("1 posts were successfully published.", None) in sent


class TestTheAdminForm:
    def test_it_requires_both_to_publish(self):
        admin = BlogPostAdmin(BlogPost, AdminSite())
        request = RequestFactory().get("/admin/")
        request.user = UserAccountFactory(admin=True)
        post = _draft(author=None, category=None)
        form_class = admin.get_form(request, post)

        form = form_class(
            data={"is_published": "on", "slug": post.slug}, instance=post
        )

        assert not form.is_valid()
        assert {"author", "category"} <= set(form.errors)


class TestTheStaffApi:
    def _staff(self) -> APIClient:
        client = APIClient()
        client.force_authenticate(
            user=UserAccountFactory(
                num_addresses=0, is_superuser=True, is_staff=True
            )
        )
        return client

    @MISSING
    def test_publishing_through_a_patch_is_a_field_error(self, lacks, field):
        post = _draft(**lacks)

        response = self._staff().patch(
            reverse("blog-post-detail", args=[post.pk]),
            {"isPublished": True},
            format="json",
        )

        assert response.status_code == 400
        assert field in response.json()["fields"]
        assert response.json()["fields"][field][0]["code"] == (
            f"{field}_required"
        )
        assert not BlogPost.objects.get(pk=post.pk).is_published

    def test_a_complete_post_is_published_through_a_patch(self):
        post = _draft(
            author=BlogAuthorFactory(), category=BlogCategoryFactory()
        )

        response = self._staff().patch(
            reverse("blog-post-detail", args=[post.pk]),
            {"isPublished": True},
            format="json",
        )

        assert response.status_code == 200
        assert BlogPost.objects.get(pk=post.pk).is_published
