from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from allauth.account.internal.flows.email_verification import verify_email
from allauth.account.models import EmailAddress
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.backends.db import SessionStore
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connections, transaction
from django.test import RequestFactory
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
from loyalty import reading, tasks
from loyalty.enum import TransactionType
from loyalty.models import PointsTransaction, ReadingStreak
from page_config.legal_disclosures import served_body
from page_config.models import legal_text_hash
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


def _read(client, **headers):
    return client.post(reverse("loyalty:loyalty-streak-read"), headers=headers)


def _summary(client):
    return client.get(reverse("loyalty:loyalty-summary")).json()["streak"]


def _badge(client, show, **headers):
    return client.put(
        reverse("loyalty:loyalty-streak-badge"),
        {"showBadge": show},
        format="json",
        headers=headers,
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
        "badge": "Διαβάζω καθημερινά",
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


def test_privacy_section_while_enabled_or_stored(customer, settings):
    settings.LOYALTY_STREAK_RETENTION_DAYS = 63
    marker = '<div id="reading-streak"><p>note</p></div>'
    before = "<p>Policy</p>"
    body = before + marker
    for language, words in (
        ("en", "63 days after your last read"),
        ("el", "63 ημέρες μετά την τελευταία σας ανάγνωση"),
    ):
        empty = served_body(body, language=language)
        assert empty == before
        assert legal_text_hash("Policy", empty) == legal_text_hash(
            "Policy", before
        )
        set_store_setting_int("LOYALTY_STREAK_POINTS", 9)
        enabled = served_body(body, language=language)
        assert words in enabled
        row = ReadingStreak.objects.create(user=customer)
        set_store_setting_int("LOYALTY_STREAK_POINTS", 0)
        assert served_body(body, language=language) == enabled
        row.delete()
        assert served_body(body, language=language) == before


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
    badge = _badge(client_for_reader, True, **{"X-Language": "en"})
    read = _read(client_for_reader, **{"X-Language": "en"})
    assert (badge.status_code, badge.json()["code"]) == (
        403,
        "unverified_email",
    )
    assert badge.json()["detail"] == (
        "Verify your email address to show the reading badge."
    )
    assert read.json()["detail"] == (
        "Verify your email address to earn reading rewards."
    )
    assert not ReadingStreak.objects.filter(user=customer).exists()


def test_badge_off_allowed_without_verified_email(
    rewards, customer, client_for_reader
):
    post = BlogPostFactory(is_published=True, num_comments=0)
    comment = BlogCommentFactory(user=customer, post=post, approved=True)
    ReadingStreak.objects.create(
        user=customer, last_read=timezone.localdate(), days=1, show_badge=True
    )
    customer.emailaddress_set.update(verified=False)
    result = _badge(client_for_reader, False)
    assert result.status_code == 200
    assert result.json()["showBadge"] is False
    assert ReadingStreak.objects.get(user=customer).show_badge is False
    rows = (
        APIClient()
        .get(reverse("blog-comment-list"), headers={"X-Language": "en"})
        .json()["results"]
    )
    assert (
        next(row for row in rows if row["id"] == comment.pk)["readingBadge"]
        is None
    )


def test_badge_off_not_blocked_by_reading_throttle(
    rewards, customer, client_for_reader, monkeypatch
):
    ReadingStreak.objects.create(
        user=customer, last_read=timezone.localdate(), days=1, show_badge=True
    )
    monkeypatch.setattr(
        "loyalty.throttles.ReadingThrottle.rate", "1/minute", raising=False
    )
    assert _read(client_for_reader).status_code == 200
    assert _read(client_for_reader).status_code == 429
    result = _badge(client_for_reader, False)
    assert result.status_code == 200
    assert result.json()["showBadge"] is False


def test_badge_has_its_own_throttle(rewards, client_for_reader, monkeypatch):
    monkeypatch.setattr(
        "loyalty.throttles.ReadingBadgeThrottle.rate",
        "1/minute",
        raising=False,
    )
    assert _badge(client_for_reader, True).status_code == 200
    assert _badge(client_for_reader, False).status_code == 429
    assert _read(client_for_reader).status_code == 200


@pytest.mark.django_db(transaction=True)
def test_unverified_read_does_not_wait_for_proof_to_commit(rewards, customer):
    customer.emailaddress_set.update(verified=False)
    terms = reading.current_terms()
    assert terms is not None
    failures = []
    answers = []
    with transaction.atomic():
        UserAccount.objects.select_for_update().get(pk=customer.pk)
        customer.emailaddress_set.update(verified=True)
        other = in_thread(
            lambda: answers.append(reading.record_read(customer, terms)),
            failures,
        )
        blocked = other.blocked_within(10)
    other.finish(30)
    assert failures == []
    assert not blocked
    assert answers == [None]
    assert not ReadingStreak.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_handover_purges_blog_when_deleted_row_showed_badge(
    rewards, customer, settings
):
    settings.DISABLE_CACHE = False
    customer.emailaddress_set.update(verified=False)
    address = EmailAddress.objects.get(user=customer)
    ReadingStreak.objects.create(
        user=customer, last_read=timezone.localdate(), days=1, show_badge=True
    )
    request = RequestFactory().post("/")
    request.session = SessionStore()
    request.session.create()
    request._messages = FallbackStorage(request)
    with (
        patch("core.tasks.invalidate_cache_surfaces_task.apply_async"),
        patch("core.cache.service.CacheService.purge") as purge,
    ):
        purge.return_value.failed_surfaces = []
        with transaction.atomic():
            verify_email(request, address)
        assert not ReadingStreak.objects.filter(user=customer).exists()
        assert invalidation.run_queued_purge() == ["blog"]
        purge.assert_called_once_with(["blog"])


@pytest.mark.django_db(transaction=True)
def test_handover_skips_blog_purge_when_badge_was_off(
    rewards, customer, settings
):
    settings.DISABLE_CACHE = False
    customer.emailaddress_set.update(verified=False)
    address = EmailAddress.objects.get(user=customer)
    ReadingStreak.objects.create(
        user=customer, last_read=timezone.localdate(), days=1, show_badge=False
    )
    request = RequestFactory().post("/")
    request.session = SessionStore()
    request.session.create()
    request._messages = FallbackStorage(request)
    with (
        patch("core.tasks.invalidate_cache_surfaces_task.apply_async"),
        patch("core.cache.service.CacheService.purge") as purge,
    ):
        with transaction.atomic():
            verify_email(request, address)
        assert not ReadingStreak.objects.filter(user=customer).exists()
        assert invalidation.run_queued_purge() == []
        purge.assert_not_called()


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
    # The customer's own answer says so too: there is nothing to switch on.
    names = {
        language: client_for_reader.get(
            reverse("loyalty:loyalty-summary"),
            headers={"X-Language": language},
        ).json()["streak"]["badge"]
        for language in ("el", "en")
    }
    assert names == {"el": "Διαβάζω καθημερινά", "en": None}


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


def test_purge_only_past_last_read_limit(customer, settings):
    settings.LOYALTY_STREAK_RETENTION_DAYS = 63
    edge = timezone.localdate() - timedelta(days=63)
    row = ReadingStreak.objects.create(user=customer, last_read=edge)
    assert tasks.purge_expired_reading_streaks.run() == 0
    row.last_read = edge - timedelta(days=1)
    row.save()
    assert tasks.purge_expired_reading_streaks.run() == 1
    assert not ReadingStreak.objects.exists()
    assert tasks.purge_expired_reading_streaks.run() == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("show", [True, False])
@pytest.mark.parametrize("enabled", [True, False])
def test_sweep_purges_shown_badges_and_disappearing_policy(
    customer, settings, show, enabled
):
    if enabled:
        set_store_setting_int("LOYALTY_STREAK_POINTS", 12)
    settings.DISABLE_CACHE = False
    ReadingStreak.objects.create(
        user=customer,
        last_read=timezone.localdate()
        - timedelta(days=settings.LOYALTY_STREAK_RETENTION_DAYS + 1),
        show_badge=show,
    )
    with (
        patch("core.tasks.invalidate_cache_surfaces_task.apply_async"),
        patch("core.cache.service.CacheService.purge") as purge,
    ):
        purge.return_value.failed_surfaces = []
        assert tasks.purge_expired_reading_streaks.run() == 1
        expected = ["blog"] if show else []
        if not enabled:
            expected.append("page_config")
        assert invalidation.run_queued_purge() == expected


def test_withdraw_badge_while_off(customer, client_for_reader):
    row = ReadingStreak.objects.create(user=customer, show_badge=True)
    response = _badge(client_for_reader, False)
    assert response.status_code == 200
    assert response.json()["showBadge"] is False
    row.refresh_from_db()
    assert row.show_badge is False
    assert _summary(client_for_reader) is None


def test_withdraw_after_programme_closes(customer, client_for_reader, rewards):
    assert _badge(client_for_reader, True).status_code == 200
    switch_store_settings(LOYALTY_ENABLED=False)
    assert _badge(client_for_reader, True).status_code == 404
    assert _badge(client_for_reader, False).json()["showBadge"] is False
    assert ReadingStreak.objects.get(user=customer).show_badge is False


def test_withdraw_without_record_while_off(client_for_reader):
    assert _badge(client_for_reader, False).status_code == 404
    assert not ReadingStreak.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_a_read_waiting_for_the_sweep_starts_with_consent_off(
    rewards, customer, settings
):
    terms = reading.current_terms()
    assert terms is not None
    ReadingStreak.objects.create(
        user=customer,
        show_badge=True,
        last_read=timezone.localdate()
        - timedelta(days=settings.LOYALTY_STREAK_RETENTION_DAYS + 1),
    )
    failures = []
    with transaction.atomic():
        ReadingStreak.objects.select_for_update().get(user=customer)
        writer = in_thread(
            lambda: reading.record_read(customer, terms), failures
        )
        blocked = writer.blocked_within(10)
        deleted = tasks.purge_expired_reading_streaks.run()
    writer.finish(30)
    assert failures == []
    assert blocked
    assert deleted == 1
    row = ReadingStreak.objects.get(user=customer)
    assert (row.days, row.last_read, row.show_badge) == (
        1,
        timezone.localdate(),
        False,
    )
