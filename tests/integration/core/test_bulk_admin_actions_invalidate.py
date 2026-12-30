"""A bulk admin action must refresh the storefront like a single save.

``queryset.update`` emits no ``post_save``, so activating, publishing or
featuring rows in bulk left the storefront cache surface (and the price
and search refresh behind the same signals) untouched until the TTL ran
out. The actions now save each row; this pins that every one marks its
surface stale, and that a row already in the target state does not.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory

from blog.admin.post import BlogPostAdmin
from blog.factories.post import BlogPostFactory
from blog.models import BlogPost
from core.cache.invalidation import (
    _pending_codes,
    connect_surface_invalidation,
    disconnect_surface_invalidation,
)
from product.admin.product import ProductAdmin
from product.factories.product import ProductFactory
from product.models.product import Product
from promotion.admin import PromotionAdmin
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import Promotion
from tag.admin import TagAdmin
from tag.factories import TagFactory
from tag.models import Tag

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _connected(settings):
    # A post's save queues its own pages, which a disabled cache skips.
    settings.DISABLE_CACHE = False
    _pending_codes(connection.schema_name).clear()
    connect_surface_invalidation(force=True)
    yield
    disconnect_surface_invalidation()
    _pending_codes(connection.schema_name).clear()


class _Purged:
    def __init__(self, purge: mock.Mock) -> None:
        self._purge = purge

    def __call__(self) -> set[str]:
        return {
            code for call in self._purge.call_args_list for code in call.args[0]
        }

    def reset(self) -> None:
        self._purge.reset_mock()


@pytest.fixture
def purged():
    """The surface codes handed to ``CacheService.purge``, flattened."""
    with mock.patch("core.cache.service.CacheService.purge") as purge:
        purge.return_value = mock.Mock(
            failed_surfaces=[], django_headline=0, nuxt_headline=0
        )
        yield _Purged(purge)


def _run(admin_class, model, action, queryset):
    admin = admin_class(model, AdminSite())
    request = RequestFactory().post("/admin/")
    request.user = get_user_model()(is_superuser=True)
    with mock.patch.object(admin_class, "message_user"):
        getattr(admin, action)(request, queryset)


class TestBulkActionsMarkTheSurfaceStale:
    def test_deactivating_products(self, purged):
        product = ProductFactory(active=True, num_images=0, num_reviews=0)
        _pending_codes(connection.schema_name).clear()
        purged.reset()

        _run(
            ProductAdmin,
            Product,
            "make_inactive",
            Product.objects.filter(pk=product.pk),
        )

        assert "products" in purged()
        assert not Product.objects.get(pk=product.pk).active

    def test_activating_products(self, purged):
        product = ProductFactory(active=False, num_images=0, num_reviews=0)
        _pending_codes(connection.schema_name).clear()
        purged.reset()

        _run(
            ProductAdmin,
            Product,
            "make_active",
            Product.objects.filter(pk=product.pk),
        )

        assert "products" in purged()
        assert Product.objects.get(pk=product.pk).active

    @pytest.mark.parametrize(
        ("action", "field", "value"),
        [
            ("publish_posts", "is_published", True),
            ("mark_as_featured", "featured", True),
        ],
    )
    def test_blog_actions(self, purged, action, field, value):
        post = BlogPostFactory(is_published=False, featured=False)
        _pending_codes(connection.schema_name).clear()
        purged.reset()

        _run(
            BlogPostAdmin, BlogPost, action, BlogPost.objects.filter(pk=post.pk)
        )

        assert "blog_posts" in purged()
        assert getattr(BlogPost.objects.get(pk=post.pk), field) is value

    def test_unpublishing_and_unfeaturing_posts(self, purged):
        post = BlogPostFactory(is_published=True, featured=True)
        _pending_codes(connection.schema_name).clear()
        purged.reset()
        queryset = BlogPost.objects.filter(pk=post.pk)

        _run(BlogPostAdmin, BlogPost, "unpublish_posts", queryset)
        _run(BlogPostAdmin, BlogPost, "unmark_as_featured", queryset)

        assert "blog_posts" in purged()
        post.refresh_from_db()
        assert not post.is_published
        assert not post.featured

    @pytest.mark.parametrize(
        ("action", "start", "end"),
        [
            ("activate_promotions", False, True),
            ("deactivate_promotions", True, False),
        ],
    )
    def test_promotion_actions(self, purged, action, start, end):
        promotion = PromotionFactory(is_active=start)
        # A coupon promotion needs a code before it is switched on.
        PromotionCodeFactory(promotion=promotion)
        _pending_codes(connection.schema_name).clear()
        purged.reset()

        _run(
            PromotionAdmin,
            Promotion,
            action,
            Promotion.objects.filter(pk=promotion.pk),
        )

        assert "promotions" in purged()
        assert Promotion.objects.get(pk=promotion.pk).is_active is end

    @pytest.mark.parametrize(
        ("action", "start", "end"),
        [("activate_tags", False, True), ("deactivate_tags", True, False)],
    )
    def test_tag_actions(self, purged, action, start, end):
        tag = TagFactory(active=start)
        _pending_codes(connection.schema_name).clear()
        purged.reset()

        _run(TagAdmin, Tag, action, Tag.objects.filter(pk=tag.pk))

        assert "tags" in purged()
        assert Tag.objects.get(pk=tag.pk).active is end


def test_a_row_already_in_the_target_state_purges_nothing(purged):
    tag = TagFactory(active=True)
    _pending_codes(connection.schema_name).clear()
    purged.reset()

    _run(TagAdmin, Tag, "activate_tags", Tag.objects.filter(pk=tag.pk))

    assert purged() == set()
