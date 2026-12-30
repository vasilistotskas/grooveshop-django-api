"""A published product or blog post that is created, changed or
unpublished is queued for the next IndexNow notification; nothing else is.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import DatabaseError, models
from django.utils import timezone

from blog.factories.post import BlogPostFactory
from blog.models.post import BlogPost
from core.publication import went_live
from indexnow.models import PendingUrl
from page_config.models import ContentPage
from product.factories.product import ProductFactory
from redirects import services
from redirects.factories import RedirectFactory
from tests.unit.indexnow.conftest import setting_reader

pytestmark = pytest.mark.django_db


def queued() -> set[str]:
    """The waiting pages, less the category each factory row brings along
    (``test_categories.py``)."""
    return {
        path
        for path in PendingUrl.objects.values_list("path", flat=True)
        if "/category/" not in path
    }


def drain() -> None:
    PendingUrl.objects.all().delete()


class TestRedirect:
    def test_the_old_address_is_queued_when_saved_and_when_removed(
        self, indexnow_on
    ):
        redirect = RedirectFactory(from_path="/παλιό")
        assert queued() == {"/παλιό"}
        drain()

        redirect.delete()

        assert queued() == {"/παλιό"}

    def test_a_paste_of_many_is_queued(self, indexnow_on):
        services.import_redirects("/a /x\n/b /y", permanent=True)

        assert queued() == {"/a", "/b"}

    def test_nothing_is_queued_while_the_store_has_it_off(self, store):
        RedirectFactory(from_path="/a")

        assert queued() == set()


class TestProduct:
    def test_a_published_product_is_queued_when_created(self, indexnow_on):
        product = ProductFactory(active=True)

        assert queued() == {f"/products/{product.id}/{product.slug}"}

    def test_a_published_product_is_queued_when_changed(self, indexnow_on):
        product = ProductFactory(active=True)
        drain()

        product.stock += 1
        product.save()

        assert queued() == {product.storefront_path}

    def test_a_product_is_queued_once_however_often_it_changes(
        self, indexnow_on
    ):
        product = ProductFactory(active=True)
        product.save()
        product.save()

        assert queued() == {product.storefront_path}

    def test_unpublishing_a_product_queues_it(self, indexnow_on):
        product = ProductFactory(active=True)
        drain()

        product.active = False
        product.save()

        assert queued() == {product.storefront_path}

    def test_a_renamed_product_is_queued_under_both_addresses(
        self, indexnow_on
    ):
        product = ProductFactory(active=True)
        old = product.storefront_path
        drain()

        product.slug = "a-new-name"
        product.save()

        assert queued() == {old, f"/products/{product.id}/a-new-name"}

    def test_a_product_renamed_as_it_is_hidden_leaves_its_old_address(
        self, indexnow_on
    ):
        product = ProductFactory(active=True)
        old = product.storefront_path
        drain()

        product.slug = "never-public"
        product.active = False
        product.save()

        assert queued() == {old}

    def test_nothing_is_queued_while_the_catalogue_is_off(self, store):
        with patch(
            "extra_settings.models.Setting.get",
            side_effect=setting_reader(
                INDEXNOW_ENABLED=True, CATALOGUE_ENABLED=False
            ),
        ):
            product = ProductFactory(active=True)
            product.save()
            product.delete()

        assert set(PendingUrl.objects.all()) == set()

    def test_deleting_a_product_queues_it(self, indexnow_on):
        product = ProductFactory(active=True)
        drain()

        product.delete()

        assert queued() == {product.storefront_path}

    def test_removing_a_product_row_queues_it(self, indexnow_on):
        product = ProductFactory(active=True)
        path = product.storefront_path
        drain()

        models.Model.delete(product)

        assert queued() == {path}

    def test_a_product_nobody_can_see_queues_nothing(self, indexnow_on):
        product = ProductFactory(active=False)
        product.name = "still a draft"
        product.save()

        assert queued() == set()

    def test_a_counter_only_save_queues_nothing(self, indexnow_on):
        product = ProductFactory(active=True)
        drain()

        product.view_count += 1
        product.save(update_fields=["view_count"])

        assert queued() == set()

    def test_a_translation_save_queues_its_product(self, indexnow_on):
        product = ProductFactory(active=True)
        drain()

        translation = product.translations.first()
        assert translation is not None
        translation.name = "A new name"
        translation.save()

        assert queued() == {product.storefront_path}

    def test_a_draft_translation_queues_nothing(self, indexnow_on):
        product = ProductFactory(active=False)
        translation = product.translations.first()
        assert translation is not None
        translation.name = "A new name"
        translation.save()

        assert queued() == set()


class TestBlogPost:
    def test_a_published_post_is_queued_when_created(self, indexnow_on):
        post = BlogPostFactory(is_published=True)

        assert queued() == {f"/blog/post/{post.id}/{post.slug}"}

    def test_unpublishing_a_post_queues_it(self, indexnow_on):
        post = BlogPostFactory(is_published=True)
        drain()

        post.is_published = False
        post.save()

        assert queued() == {post.storefront_path}

    def test_deleting_a_post_queues_it(self, indexnow_on):
        post = BlogPostFactory(is_published=True)
        path = post.storefront_path
        drain()

        post.delete()

        assert queued() == {path}

    def test_a_draft_queues_nothing(self, indexnow_on):
        post = BlogPostFactory(is_published=False)
        post.save()

        assert queued() == set()

    def test_a_translation_save_queues_its_post(self, indexnow_on):
        post = BlogPostFactory(is_published=True)
        drain()

        translation = post.translations.first()
        assert translation is not None
        translation.title = "A new title"
        translation.save()

        assert queued() == {post.storefront_path}


class TestScheduledPost:
    """A post dated in the future answers 404 until its date: it is
    announced when the date passes, not when it is saved."""

    def test_saving_a_post_dated_ahead_queues_nothing(self, indexnow_on):
        BlogPostFactory(
            is_published=True,
            published_at=timezone.now() + timedelta(hours=1),
        )

        assert queued() == set()

    def test_it_is_queued_when_it_goes_live(self, indexnow_on):
        post = BlogPostFactory(
            is_published=True,
            published_at=timezone.now() - timedelta(seconds=1),
        )
        drain()

        went_live.send(sender=BlogPost, instance=post)

        assert queued() == {post.storefront_path}

    def test_moving_a_live_post_into_the_future_queues_it(self, indexnow_on):
        post = BlogPostFactory(is_published=True)
        drain()

        post.published_at = timezone.now() + timedelta(hours=1)
        post.save()

        assert queued() == {post.storefront_path}

    def test_a_model_indexnow_does_not_track_queues_nothing(self, indexnow_on):
        post = BlogPostFactory(is_published=True)
        drain()

        went_live.send(sender=ContentPage, instance=post)

        assert queued() == set()


class TestSwitchedOff:
    def test_a_store_that_did_not_switch_it_on_queues_nothing(self, store):
        with patch(
            "extra_settings.models.Setting.get",
            side_effect=setting_reader(),
        ):
            ProductFactory(active=True)
            BlogPostFactory(is_published=True)

        assert queued() == set()

    def test_the_control_plane_queues_nothing(
        self, store, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(None)
        with patch(
            "extra_settings.models.Setting.get",
            side_effect=setting_reader(INDEXNOW_ENABLED=True),
        ):
            ProductFactory(active=True)

        assert queued() == set()


def test_a_failed_go_live_queue_write_fails_the_sweep(indexnow_on):
    """The sweep must repeat its window rather than move past an
    unannounced page (``core.publication``)."""
    post = BlogPostFactory(is_published=True)
    drain()

    with (
        patch("indexnow.signals.queue", side_effect=DatabaseError("down")),
        pytest.raises(DatabaseError),
    ):
        went_live.send(sender=BlogPost, instance=post)
