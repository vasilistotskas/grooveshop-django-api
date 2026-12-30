"""A change the storefront can see must purge its cache surface.

The bulk admin actions (#259) were fixed to save per row, but these
paths still left the cached storefront stale until the TTL:

* moderating a review or a blog comment (``queryset.update``, and the
  models were not on any surface);
* a coupon code, which the offers listing prints, and which the admin
  generates with ``bulk_create``;
* a promotion window opening or closing, where nothing is saved;
* a VAT edit, which reprices products with ``bulk_update``.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory
from django.utils import timezone

from blog.admin.comment import BlogCommentAdmin
from blog.factories.comment import BlogCommentFactory
from blog.models import BlogComment
from core.cache.invalidation import (
    _pending_codes,
    connect_surface_invalidation,
    disconnect_surface_invalidation,
)
from product.admin.review import ProductReviewAdmin
from product.enum.review import ReviewStatus
from product.factories.product import ProductFactory
from product.factories.review import ProductReviewFactory
from product.models.review import ProductReview
from product.tasks import sync_price_records
from promotion import offer_sync
from promotion.admin import _create_codes
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _connected(settings):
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


def _admin_call(admin_class, model, name, *args):
    admin = admin_class(model, AdminSite())
    request = RequestFactory().post("/admin/", {"_form_submitted": "on"})
    request.user = get_user_model()(is_superuser=True)
    with (
        mock.patch.object(admin_class, "message_user"),
        mock.patch.object(admin_class, "_back_to", create=True),
    ):
        return getattr(admin, name)(request, *args)


class TestModeration:
    @pytest.mark.parametrize(
        ("action", "status"),
        [
            ("approve_reviews", ReviewStatus.TRUE),
            ("reject_reviews", ReviewStatus.FALSE),
        ],
    )
    def test_bulk_moderating_reviews(self, purged, action, status):
        review = ProductReviewFactory(
            status=ReviewStatus.NEW
            if status == ReviewStatus.TRUE
            else ReviewStatus.TRUE
        )
        purged.reset()

        _admin_call(
            ProductReviewAdmin,
            ProductReview,
            action,
            ProductReview.objects.filter(pk=review.pk),
        )

        assert "products" in purged()
        review.refresh_from_db()
        assert review.status == status
        assert review.is_published is (status == ReviewStatus.TRUE)

    @pytest.mark.parametrize(
        ("action", "status"),
        [
            ("approve_review", ReviewStatus.TRUE),
            ("reject_review", ReviewStatus.FALSE),
        ],
    )
    def test_moderating_one_review(self, purged, action, status):
        review = ProductReviewFactory(
            status=ReviewStatus.NEW
            if status == ReviewStatus.TRUE
            else ReviewStatus.TRUE
        )
        purged.reset()

        _admin_call(ProductReviewAdmin, ProductReview, action, str(review.pk))

        assert "products" in purged()

    @pytest.mark.parametrize(
        ("action", "start"),
        [("approve_comments", False), ("unapprove_comments", True)],
    )
    def test_moderating_comments(self, purged, action, start):
        comment = BlogCommentFactory(approved=start)
        purged.reset()

        _admin_call(
            BlogCommentAdmin,
            BlogComment,
            action,
            BlogComment.objects.filter(pk=comment.pk),
        )

        assert "blog_posts" in purged()
        comment.refresh_from_db()
        assert comment.approved is (not start)


class TestCouponCodes:
    def test_editing_a_code(self, purged):
        code = PromotionCodeFactory()
        purged.reset()

        code.is_active = False
        code.save()

        assert "promotions" in purged()

    def test_generating_codes(self, purged):
        promotion = PromotionFactory()
        purged.reset()

        created = _create_codes(
            promotion, 3, prefix="X-", length=6, usage_limit=None
        )

        assert created == 3
        assert "promotions" in purged()


class TestPromotionWindow:
    def test_a_window_closing_purges_the_offers(self, purged):
        now = timezone.now()
        PromotionFactory(
            starts_at=now - timedelta(days=2),
            ends_at=now - timedelta(minutes=5),
        )
        purged.reset()

        offer_sync.refresh_window_changes(now)

        assert "promotions" in purged()

    def test_a_window_opening_purges_the_offers(self, purged):
        now = timezone.now()
        PromotionFactory(starts_at=now - timedelta(minutes=5))
        purged.reset()

        offer_sync.refresh_window_changes(now)

        assert "promotions" in purged()

    def test_no_edge_crossed_purges_nothing(self, purged):
        now = timezone.now()
        PromotionFactory(
            starts_at=now - timedelta(days=5),
            ends_at=now + timedelta(days=5),
        )
        purged.reset()

        offer_sync.refresh_window_changes(now)

        assert "promotions" not in purged()


class TestVatRate:
    def test_a_rate_edit_purges_the_products(self, purged):
        vat = VatFactory(value=24)
        ProductFactory(vat=vat, num_images=0, num_reviews=0)
        purged.reset()

        # ``Vat.value`` is unique: 9 is not a seeded rate.
        vat.value = 9
        vat.save()

        assert "products" in purged()

    def test_the_task_purges_when_the_records_are_already_right(self, purged):
        # What a migration leaves behind it: nothing to re-record, and pages
        # that still say what the rows said before.
        product = ProductFactory(num_images=0, num_reviews=0)
        purged.reset()

        sync_price_records([product.pk])

        assert "products" in purged()
