from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connections, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from extra_settings.models import Setting
from rest_framework.test import APIClient

from blog.factories.comment import BlogCommentFactory
from blog.factories.post import BlogPostFactory
from blog.models.comment import BlogComment
from blog.serializers.comment import BlogCommentSerializer
from core.cache import invalidation
from loyalty import reading
from loyalty.enum import TransactionType
from loyalty.models import PointsTransaction, ReadingStreak
from page_config.legal_disclosures import expand_generated_blocks
from tests.utils.concurrency import in_thread
from tests.utils.referrals import shopper
from tests.utils.staff import store_tenant
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)
from user.models.account import UserAccount
from user.services.gdpr import anonymise_and_delete_user, compile_user_data

pytestmark = pytest.mark.django_db


@pytest.fixture
def customer():
    switch_store_settings(LOYALTY_ENABLED=True)
    return shopper("reader@example.com")


@pytest.fixture
def client_for_reader(customer):
    client = APIClient()
    client.force_authenticate(customer)
    return client


@pytest.fixture
def rewards():
    set_store_setting_int("LOYALTY_STREAK_POINTS", 12)
    set_store_setting_int("LOYALTY_STREAK_DAYS", 2)


def _read(client):
    return client.post(reverse("loyalty:loyalty-streak-read"))


def _summary(client):
    return client.get(reverse("loyalty:loyalty-summary")).json()["streak"]


def _badge(client, show):
    return client.put(
        reverse("loyalty:loyalty-streak-badge"),
        {"showBadge": show},
        format="json",
    )


def test_off_by_default(client_for_reader):
    result = _read(client_for_reader)
    assert (result.status_code, result.json()["code"]) == (404, "streak_off")
    assert _summary(client_for_reader) is None
    assert _badge(client_for_reader, True).status_code == 404
    assert not ReadingStreak.objects.exists()


def test_only_verified_customers(rewards, customer, client_for_reader):
    assert _read(APIClient()).status_code == 401
    customer.emailaddress_set.update(verified=False)
    result = _read(client_for_reader)
    assert (result.status_code, result.json()["code"]) == (
        403,
        "unverified_email",
    )
    assert not ReadingStreak.objects.exists()


def test_midnight_and_completion(rewards, customer, client_for_reader):
    before = datetime(2026, 3, 29, 20, 59, tzinfo=UTC)
    first = {
        "days": 1,
        "longest": 1,
        "completed": False,
        "readToday": True,
        "target": 2,
        "points": 12,
        "graceDays": 1,
        "graceUsed": 0,
        "showBadge": False,
    }
    with timezone.override("Europe/Athens"):
        with patch("django.utils.timezone.now", return_value=before):
            assert _read(client_for_reader).json() == first
            assert _read(client_for_reader).json() == first
            assert _summary(client_for_reader) == first
        with patch(
            "django.utils.timezone.now",
            return_value=before + timedelta(minutes=1),
        ):
            assert _read(client_for_reader).json() == {
                **first,
                "days": 2,
                "longest": 2,
                "completed": True,
            }
        with patch(
            "django.utils.timezone.now", return_value=before + timedelta(days=2)
        ):
            assert _summary(client_for_reader)["days"] == 0
            assert _read(client_for_reader).json() == {**first, "longest": 2}
    customer.refresh_from_db()
    bonus = PointsTransaction.objects.get(user=customer)
    assert (bonus.transaction_type, bonus.points, customer.total_xp) == (
        TransactionType.BONUS,
        12,
        0,
    )


def test_grace_does_not_count_as_reading(customer, client_for_reader):
    set_store_setting_int("LOYALTY_STREAK_POINTS", 9)
    start = timezone.now()
    for gap, expected in [(0, (1, 0)), (2, (2, 1)), (4, (1, 0))]:
        with patch(
            "django.utils.timezone.now",
            return_value=start + timedelta(days=gap),
        ):
            result = _read(client_for_reader).json()
            assert (result["days"], result["graceUsed"]) == expected


def test_ledger_rejects_a_second_completion(
    rewards, customer, client_for_reader
):
    set_store_setting_int("LOYALTY_STREAK_DAYS", 1)
    assert _read(client_for_reader).status_code == 200
    ReadingStreak.objects.filter(user=customer).delete()
    terms = reading.current_terms()
    assert terms is not None
    with pytest.raises(IntegrityError):
        reading.record_read(customer, terms)
    assert not ReadingStreak.objects.exists()
    assert PointsTransaction.objects.get(user=customer).points == 12


@pytest.mark.django_db(transaction=True)
def test_concurrent_reads_pay_once(rewards, customer):
    set_store_setting_int("LOYALTY_STREAK_DAYS", 1)
    terms = reading.current_terms()
    assert terms is not None
    failures = []
    with transaction.atomic():
        first = reading.record_read(customer, terms)
        answers = []
        other = in_thread(
            lambda: answers.append(reading.record_read(customer, terms)),
            failures,
        )
        assert other.blocked_within(10)
    other.finish(30)
    assert failures == []
    assert answers == [first]
    assert PointsTransaction.objects.get(user=customer).points == 12


def test_export_and_erasure(rewards, customer, client_for_reader):
    _badge(client_for_reader, True)
    _read(client_for_reader)
    assert compile_user_data(customer)["loyalty"]["reading_streak"] == {
        "days": 1,
        "longest": 1,
        "grace_used": 0,
        "completed": False,
        "show_badge": True,
        "last_read": timezone.localdate().isoformat(),
    }
    anonymise_and_delete_user(customer)
    assert not ReadingStreak.objects.exists()


def test_public_badge_requires_opt_in(rewards, customer, client_for_reader):
    post = BlogPostFactory(is_published=True, num_comments=0)
    comment = BlogCommentFactory(user=customer, post=post, approved=True)

    def badge(language):
        rows = (
            APIClient()
            .get(reverse("blog-comment-list"), headers={"X-Language": language})
            .json()["results"]
        )
        return next(row for row in rows if row["id"] == comment.pk)[
            "readingBadge"
        ]

    _read(client_for_reader)
    assert badge("en") is None
    assert _badge(client_for_reader, True).json()["showBadge"] is True
    assert badge("el") == "Διαβάζω καθημερινά"
    assert badge("en") == "Daily reader"
    Setting.objects.update_or_create(
        name="LOYALTY_STREAK_BADGE_EN",
        defaults={
            "value_type": Setting.TYPE_STRING,
            "value_string": "Bookworm",
        },
    )
    assert badge("en") == "Bookworm"
    set_store_setting_int("LOYALTY_STREAK_POINTS", 0)
    assert badge("en") is None


def test_badges_need_no_query_per_author(
    rewards, customer, django_assert_num_queries
):
    post = BlogPostFactory(is_published=True, num_comments=0)
    for author in [customer, shopper("second@example.com")]:
        BlogCommentFactory(user=author, post=post, approved=True)
        ReadingStreak.objects.create(
            user=author, last_read=timezone.localdate(), days=1, show_badge=True
        )
    rows = list(BlogComment.objects.for_list().filter(post=post))
    serializer = BlogCommentSerializer()
    assert serializer.get_reading_badge(rows[0]) == "Διαβάζω καθημερινά"
    with django_assert_num_queries(0):
        assert serializer.get_reading_badge(rows[1]) == "Διαβάζω καθημερινά"


def test_privacy_section_only_while_enabled(customer):
    marker = '<div id="reading-streak"><p>note</p></div>'
    assert expand_generated_blocks(marker, language="en") == ""
    set_store_setting_int("LOYALTY_STREAK_POINTS", 9)
    assert (
        expand_generated_blocks(marker, language="en").splitlines()[1]
        == "<h2>Daily reading rewards</h2>"
    )
    switch_store_settings(LOYALTY_ENABLED=False)
    assert expand_generated_blocks(marker, language="en") == ""


def test_throttle_is_per_reader(rewards, client_for_reader, monkeypatch):
    monkeypatch.setattr(
        "loyalty.throttles.ReadingThrottle.rate", "1/minute", raising=False
    )
    other = APIClient()
    other.force_authenticate(shopper("other@example.com"))
    assert _read(client_for_reader).status_code == 200
    assert _read(client_for_reader).status_code == 429
    assert _read(other).status_code == 200


def test_a_store_without_a_blog_records_nothing(rewards, client_for_reader):
    tenant = store_tenant(
        "without_blog", blog_enabled=False, loyalty_enabled=True
    )
    with patch.object(connections[DEFAULT_DB_ALIAS], "tenant", tenant):
        assert _read(client_for_reader).status_code == 404
        assert _summary(client_for_reader) is None
    assert not ReadingStreak.objects.exists()


def test_expired_run_and_withdrawn_consent_hide_the_badge(
    rewards, customer, client_for_reader
):
    post = BlogPostFactory(is_published=True, num_comments=0)
    comment = BlogCommentFactory(user=customer, post=post, approved=True)

    def shown():
        url = reverse("blog-post-comments", kwargs={"pk": post.pk})
        rows = (
            APIClient().get(url, headers={"X-Language": "en"}).json()["results"]
        )
        return next(row for row in rows if row["id"] == comment.pk)[
            "readingBadge"
        ]

    _badge(client_for_reader, True)
    assert shown() is None
    _read(client_for_reader)
    assert shown() == "Daily reader"
    with patch(
        "django.utils.timezone.now",
        return_value=timezone.now() + timedelta(days=3),
    ):
        assert shown() is None
    _badge(client_for_reader, False)
    assert shown() is None


def test_badge_requires_verified_email(rewards, customer, client_for_reader):
    customer.emailaddress_set.update(verified=False)
    result = _badge(client_for_reader, True)
    assert result.status_code == 403
    assert result.json() == _read(client_for_reader).json()
    assert not ReadingStreak.objects.filter(user=customer).exists()


def test_badge_shares_the_read_limit(rewards, client_for_reader, monkeypatch):
    monkeypatch.setattr(
        "loyalty.throttles.ReadingThrottle.rate", "1/minute", raising=False
    )
    assert _read(client_for_reader).status_code == 200
    assert _badge(client_for_reader, True).status_code == 429


@pytest.mark.django_db(transaction=True)
def test_badge_waits_for_the_account_lock(rewards, customer):
    terms = reading.current_terms()
    assert terms is not None
    ReadingStreak.objects.create(user=customer)
    failures = []
    with transaction.atomic():
        UserAccount.objects.select_for_update().get(pk=customer.pk)
        other = in_thread(
            lambda: reading.set_badge(customer, True, terms), failures
        )
        blocked = other.blocked_within(10)
    other.finish(30)
    assert failures == []
    assert blocked
    assert ReadingStreak.objects.get(user=customer).show_badge is True


@pytest.mark.django_db(transaction=True)
def test_badge_change_purges_blog(rewards, client_for_reader, settings):
    settings.DISABLE_CACHE = False
    with (
        patch("core.tasks.invalidate_cache_surfaces_task.apply_async"),
        patch("core.cache.service.CacheService.purge") as purge,
    ):
        purge.return_value.failed_surfaces = []
        assert _badge(client_for_reader, True).status_code == 200
        assert invalidation.run_queued_purge() == ["blog"]
        purge.assert_called_once_with(["blog"])


def test_post_comment_queries_do_not_grow_with_readers(rewards, customer):
    post = BlogPostFactory(is_published=True, num_comments=0)
    url = reverse("blog-post-comments", kwargs={"pk": post.pk})
    client = APIClient()

    def add_reader(author):
        BlogCommentFactory(post=post, user=author, approved=True)
        ReadingStreak.objects.create(
            user=author, last_read=timezone.localdate(), days=1, show_badge=True
        )

    def query_count(count):
        with CaptureQueriesContext(connections[DEFAULT_DB_ALIAS]) as queries:
            rows = client.get(url, headers={"X-Language": "en"}).json()[
                "results"
            ]
        assert [row["readingBadge"] for row in rows] == ["Daily reader"] * count
        return len(queries)

    add_reader(customer)
    query_count(1)
    one = query_count(1)
    add_reader(shopper("another@example.com"))
    add_reader(shopper("third@example.com"))
    assert query_count(3) == one


def test_deleted_comment_author_has_no_badge(rewards, customer):
    post = BlogPostFactory(is_published=True, num_comments=0)
    author = shopper("gone@example.com")
    comment = BlogCommentFactory(post=post, user=author, approved=True)
    author.delete()
    rows = APIClient().get(reverse("blog-comment-list")).json()["results"]
    row = next(row for row in rows if row["id"] == comment.pk)
    assert (row["user"], row["readingBadge"]) == (None, None)


def test_blank_badge_name_hides_it(rewards, customer, client_for_reader):
    post = BlogPostFactory(is_published=True, num_comments=0)
    comment = BlogCommentFactory(post=post, user=customer, approved=True)
    assert _read(client_for_reader).status_code == 200
    assert _badge(client_for_reader, True).json()["showBadge"] is True
    Setting.objects.update_or_create(
        name="LOYALTY_STREAK_BADGE_EN",
        defaults={"value_type": Setting.TYPE_STRING, "value_string": "   "},
    )
    rows = (
        APIClient()
        .get(reverse("blog-comment-list"), headers={"X-Language": "en"})
        .json()["results"]
    )
    assert (
        next(row for row in rows if row["id"] == comment.pk)["readingBadge"]
        is None
    )


def test_completed_run_keeps_badge_while_still_reading(rewards, customer):
    post = BlogPostFactory(is_published=True, num_comments=0)
    comment = BlogCommentFactory(post=post, user=customer, approved=True)
    row = ReadingStreak.objects.create(
        user=customer,
        last_read=timezone.localdate(),
        days=2,
        completed=True,
        show_badge=True,
    )
    today = timezone.localdate()
    for gap, used, visible in [
        (1, 1, True),
        (2, 0, True),
        (2, 1, False),
        (3, 0, False),
    ]:
        row.last_read = today - timedelta(days=gap)
        row.grace_used = used
        row.save()
        comment.refresh_from_db()
        badge = BlogCommentSerializer().get_reading_badge(comment)
        assert badge == ("Διαβάζω καθημερινά" if visible else None)
