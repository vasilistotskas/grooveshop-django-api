"""The demo store's reviews: the plan and the seeded rows.

``devtools.demo_reviews`` plans the reviews and
``devtools.demo_store.catalogue.seed_reviews`` writes them, with
dedicated reviewer accounts whose COMPLETED orders make each review a
verified purchase.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.utils import timezone

from devtools import demo_reviews
from devtools.demo_catalogue import (
    PRODUCTS,
    arrival_days_ago,
    arrival_hour,
)
from devtools.demo_store import catalogue
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from pay_way.models import PayWay
from product.enum.review import RateEnum
from product.models import (
    Product,
    ProductReview,
)


class TestReviewPlan(TestCase):
    """The shape of the review history, without a database."""

    @classmethod
    def setUpTestData(cls):
        cls.plan = demo_reviews.build_plan()
        cls.by_product: dict[str, list] = {}
        for review in cls.plan.reviews:
            cls.by_product.setdefault(review.product, []).append(review)

    def test_every_review_targets_a_seeded_product(self):
        slugs = {row.slug for row in PRODUCTS}
        assert {review.product for review in self.plan.reviews} <= slugs

    def test_every_product_is_reviewed_between_eight_and_fifty_times(self):
        slugs = {row.slug for row in PRODUCTS}
        assert set(self.by_product) == slugs
        counts = [len(reviews) for reviews in self.by_product.values()]
        assert min(counts) >= 8
        assert max(counts) <= 50
        assert max(counts) >= 40, "no product reads as a bestseller"
        assert sum(counts) >= 800

    def test_rates_are_valid_choices(self):
        """``ProductReview.rate`` is 1..10, not 1..5 — the storefront
        maps it with ``rate * 0.099 * starCountMax``.
        """
        valid = {choice.value for choice in RateEnum}
        for review in self.plan.reviews:
            assert review.rate in valid, review

    def test_product_reviewer_pairs_are_unique(self):
        """``ProductReview`` has a UniqueConstraint on (product, user)."""
        pairs = [(r.product, r.reviewer) for r in self.plan.reviews]
        assert len(pairs) == len(set(pairs))

    def test_reviewers_are_in_range(self):
        pool = len(demo_reviews.REVIEWER_POOL)
        for review in self.plan.reviews:
            assert 0 <= review.reviewer < pool

    def test_the_spread_is_positive_with_some_one_and_two_stars(self):
        rates = [review.rate for review in self.plan.reviews]
        stars = sum(rates) / len(rates) / 2
        assert 3.8 <= stars <= 4.5, stars
        low = [rate for rate in rates if rate <= 4]
        assert 0.03 <= len(low) / len(rates) <= 0.15
        assert {1, 2} & set(rates), "no one-star review at all"
        assert {3, 4} & set(rates), "no two-star review at all"
        assert rates.count(10) > rates.count(8) > rates.count(6)

    def test_a_busy_product_always_has_a_critical_review(self):
        """A "lowest rating first" sort needs something to show."""
        for slug, reviews in self.by_product.items():
            if len(reviews) >= demo_reviews.LOW_RATE_MINIMUM_REVIEWS and (
                demo_reviews.quality_tier(slug) != "strong"
            ):
                assert any(r.rate <= demo_reviews.LOW_RATE_MAX for r in reviews)

    def test_the_plan_is_deterministic(self):
        assert demo_reviews.build_plan() == self.plan

    def test_the_wording_is_varied_and_in_both_languages(self):
        comments = [r.comment for r in self.plan.reviews if r.comment[0]]
        assert len(comments) >= 0.8 * len(self.plan.reviews)
        for el, en in comments:
            assert el.strip() and en.strip()
            assert any("Ͱ" <= char <= "Ͽ" for char in el), el
            assert not any("Ͱ" <= char <= "Ͽ" for char in en), en
        assert len(set(comments)) >= 0.8 * len(comments)
        for reviews in self.by_product.values():
            texts = [r.comment for r in reviews if r.comment[0]]
            assert len(texts) == len(set(texts)), "a product repeats itself"
        assert any(not r.comment[0] for r in self.plan.reviews), "no star-only"

    def test_the_tone_follows_the_rate(self):
        negative_openers = {el for el, _ in demo_reviews.OPENERS["negative"]}
        positive_openers = {el for el, _ in demo_reviews.OPENERS["positive"]}
        for review in self.plan.reviews:
            text = review.comment[0]
            if review.rate >= demo_reviews.POSITIVE_FROM:
                assert not any(text.startswith(o) for o in negative_openers)
            if review.rate <= demo_reviews.LOW_RATE_MAX:
                assert not any(text.startswith(o) for o in positive_openers)

    def test_every_category_has_words_for_every_tone(self):
        for row in PRODUCTS:
            bank = demo_reviews.BODIES[row.category]
            assert set(bank) == {"positive", "mixed", "negative"}
            for phrases in bank.values():
                assert len(phrases) >= 3

    def test_the_pool_is_dedicated_demo_accounts(self):
        """Never a prod-cloned address: a staging refresh must not
        publish invented opinions under a real customer's name.
        """
        emails = [email for email, _first, _last in demo_reviews.REVIEWER_POOL]
        assert len(emails) == len(set(emails))
        assert len(emails) >= 46
        for email in emails:
            assert email.endswith("@staging.invalid"), email

    def test_the_blogs_commenters_are_still_in_the_pool(self):
        pool = {email for email, _first, _last in demo_reviews.REVIEWER_POOL}
        for email, _first, _last in demo_reviews.DEMO_REVIEWERS:
            assert email in pool
            assert email.startswith("demo-shopper-")

    def test_every_review_follows_an_order_that_could_have_held_it(self):
        """A verified purchase is a COMPLETED order containing the
        product, placed after it existed and a week before the review.
        """
        orders: dict[tuple[int, str], list] = {}
        for order in self.plan.orders:
            for slug, quantity in order.lines:
                assert quantity >= 1
                orders.setdefault((order.reviewer, slug), []).append(order)
        for review in self.plan.reviews:
            held_by = orders.get((review.reviewer, review.product))
            assert held_by, review
            (order,) = held_by
            anchor = datetime(2026, 1, 1, tzinfo=UTC)
            arrived = (
                anchor
                - timedelta(days=arrival_days_ago(review.product))
                + timedelta(hours=arrival_hour(review.product))
            )
            ordered = demo_reviews._stamp(anchor, order.days_ago, order.key)
            assert ordered > arrived, (review.product, ordered, arrived)
            assert (
                review.days_ago
                <= order.days_ago - demo_reviews.ORDER_TO_REVIEW_DAYS
            )
            assert review.days_ago >= 1

    def test_a_strong_product_has_no_review_below_three_stars(self):
        """Three stars is a rate of 6; the tier is defined by that floor."""
        strong = [
            slug
            for slug in self.by_product
            if demo_reviews.quality_tier(slug) == "strong"
        ]
        assert strong, "no product lands in the strong tier"
        for slug in strong:
            assert min(r.rate for r in self.by_product[slug]) >= 6, slug

    def test_order_keys_are_unique_and_follow_the_content(self):
        keys = [order.key for order in self.plan.orders]
        assert len(keys) == len(set(keys))
        order = self.plan.orders[0]
        moved = demo_reviews.PlannedOrder(
            order.reviewer, order.lines, order.days_ago + 1
        )
        assert moved.key != order.key


class TestReviewSeed:
    """The seeder writes the plan, silently, and a second run is a no-op."""

    @pytest.fixture
    def seeded(self, demo_tenant, monkeypatch):

        monkeypatch.setattr(catalogue, "ensure_assets", lambda keys: {})
        monkeypatch.setattr(
            catalogue, "storage_name", lambda key: f"uploads/{key}.avif"
        )
        catalogue.seed_categories()
        catalogue.seed_products()
        if not PayWay.objects.filter(settlement=PaySettlement.ONLINE).exists():
            PayWayFactory.create_online_payment()
        return catalogue.seed_reviews()

    def test_every_planned_review_is_written_and_verified(self, seeded):

        plan = demo_reviews.build_plan()
        assert seeded["reviews_created"] == len(plan.reviews)
        reviews = ProductReview.objects.for_list().filter(
            user__email__startswith="demo-"
        )
        assert reviews.count() == len(plan.reviews)
        assert not reviews.filter(verified_purchase=False).exists()
        assert not reviews.exclude(status="TRUE").exists()
        assert not reviews.filter(is_published=False).exists()

    def test_the_reviews_carry_both_languages(self, seeded):

        review = (
            ProductReview.objects.filter(translations__comment__gt="")
            .distinct()
            .first()
        )
        assert review is not None
        assert review.get_translation("el").comment
        assert review.get_translation("en").comment

    def test_reviews_and_orders_are_dated_in_the_past(self, seeded):

        now = timezone.now()
        assert not ProductReview.objects.filter(created_at__gt=now).exists()
        orders = Order.objects.filter(metadata__has_key="demo_review_seed")
        assert orders.count() == seeded["orders_created"]
        assert not orders.filter(created_at__gt=now).exists()
        assert not orders.exclude(status="COMPLETED").exists()
        assert not orders.exclude(payment_status="COMPLETED").exists()
        assert orders.filter(created_at__lt=now - timedelta(days=100)).exists()

    def test_the_orders_total_what_the_shopper_owed(self, seeded):

        for order in Order.objects.filter(metadata__has_key="demo_review_seed")[
            :25
        ]:
            assert order.amount_due.amount > 0
            assert order.amount_due == order.calculate_order_total_amount()
            assert order._payment_consistency_errors() == {}
            assert order.pay_way_key

    def test_a_second_run_changes_nothing(self, seeded):

        before = (
            ProductReview.objects.count(),
            Order.objects.count(),
            set(ProductReview.objects.values_list("pk", flat=True)),
        )
        report = catalogue.seed_reviews()

        assert "reviews_created" not in report
        assert "reviews_updated" not in report
        assert "reviews_removed" not in report
        assert "orders_created" not in report
        assert "orders_removed" not in report
        assert report["reviews_unchanged"] == before[0]
        assert (
            ProductReview.objects.count(),
            Order.objects.count(),
            set(ProductReview.objects.values_list("pk", flat=True)),
        ) == before

    def test_an_edited_review_is_put_back_and_a_foreign_one_is_left(
        self, seeded
    ):

        mine = ProductReview.objects.filter(
            user__email__startswith="demo-reviewer-"
        ).first()
        original_rate = mine.rate
        ProductReview.objects.filter(pk=mine.pk).update(
            rate=1 if original_rate != 1 else 2
        )
        outsider = get_user_model().objects.create(
            email="real-customer@example.com"
        )
        theirs = ProductReview.objects.create(
            product=Product.objects.filter(slug__startswith="demo-").first(),
            user=outsider,
            rate=3,
            status="TRUE",
        )

        report = catalogue.seed_reviews()

        mine.refresh_from_db()
        assert mine.rate == original_rate
        assert report["reviews_updated"] == 1
        assert ProductReview.objects.filter(pk=theirs.pk).exists()

    def test_a_review_the_plan_no_longer_holds_is_removed(self, seeded):

        product = Product.objects.get(slug="demo-cable-usbc-1m-black")
        planned = {
            (r.product, r.reviewer) for r in demo_reviews.build_plan().reviews
        }
        spare = next(
            email
            for index, (email, _f, _l) in enumerate(demo_reviews.REVIEWER_POOL)
            if (product.slug, index) not in planned
        )
        stray = ProductReview.objects.create(
            product=product,
            user=get_user_model().objects.get(email=spare),
            rate=10,
            status="TRUE",
        )

        report = catalogue.seed_reviews()

        assert report["reviews_removed"] == 1
        assert not ProductReview.objects.filter(pk=stray.pk).exists()

    def test_seeding_is_silent(
        self,
        demo_tenant,
        monkeypatch,
        settings,
        django_capture_on_commit_callbacks,
    ):

        monkeypatch.setattr(catalogue, "ensure_assets", lambda keys: {})
        monkeypatch.setattr(
            catalogue, "storage_name", lambda key: f"uploads/{key}.avif"
        )
        catalogue.seed_categories()
        catalogue.seed_products()

        if not PayWay.objects.filter(settlement=PaySettlement.ONLINE).exists():
            PayWayFactory.create_online_payment()

        mail.outbox = []
        with (
            mock.patch("celery.app.task.Task.apply_async") as dispatched,
            django_capture_on_commit_callbacks(execute=True),
        ):
            catalogue.seed_reviews()

        assert mail.outbox == []
        dispatched.assert_not_called()

    def test_reviews_are_still_written_without_an_online_pay_way(
        self, demo_tenant, monkeypatch
    ):

        monkeypatch.setattr(catalogue, "ensure_assets", lambda keys: {})
        monkeypatch.setattr(
            catalogue, "storage_name", lambda key: f"uploads/{key}.avif"
        )
        catalogue.seed_categories()
        catalogue.seed_products()
        PayWay.objects.all().delete()

        report = catalogue.seed_reviews()

        assert report["orders_skipped_no_pay_way"] == 1
        assert report["reviews_created"] > 0
        assert ProductReview.objects.count() == report["reviews_created"]
