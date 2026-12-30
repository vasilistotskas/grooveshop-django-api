"""The store dashboard page end to end: markup, and what it costs.

The budget is measured, not guessed: before the dashboard was split
into widgets a warm ``/admin/`` ran 128 queries, 118 of them a context
processor resolving a setting no admin template reads.
"""

from __future__ import annotations

import re

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from admin.dashboard.store import queries
from contact.factories import ContactFactory
from order.factories.order import OrderFactory
from product.enum.review import ReviewStatus
from product.factories.product import ProductFactory
from product.factories.review import ProductReviewFactory
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

# Superuser, warm cache: session + user + usersessions, the per-request
# alerts (legal pages, and the settings of the merchant's legal identity)
# and the sidebar's feature switches (eleven store settings and the active
# carriers). Every setting read is a query of its own HERE: the test
# database has no Setting rows, and ``Setting.get`` caches a key only
# once its row is read - in production every declared setting has a row
# and these reads are cache hits. Measured 2026-10-17 (39 warm, 69 cold: the
# follow-up counter reads ORDER_FOLLOW_UP_DAYS and four more counts add a
# query each; 70 cold on 2026-10-19: the lost-dispute counter is one more
# count; 79 cold on 2026-10-30: revenue is the turnover of ``order.reporting.turnover``,
# three queries each for this period, the one before and the chart's
# buckets; 81 cold on 2026-11-10: the ACS voucher requests to check and
# the ACS vouchers matching no order are a count each; 82 cold the same
# day: the ACS voucher hold is one more count; 83 cold on 2026-11-22: the
# payments to review are one more count; 84 cold on 2026-12-02: allauth 65.23
# tracks a session with an UPDATE first, one query more on the request that
# creates the tracked session and one fewer on every later one; 40 warm /
# 85 cold on 2026-12-13: the What's New header badge adds one unread_count
# query per page in each_context; 41 warm / 86 cold on 2026-12-22: with the
# loyalty programme off, its Friend referrals page is one more look for
# rows; 90 cold the same day: the returned parcels to check in myDATA and
# those with no return receipt are a count each, and the receipts' register
# and its counter are asked once whether they hold rows, as every page of a
# feature that is off; 92 cold on 2026-12-24: the gift card withdrawals page
# is one more such look, and the campaigns something paused are one query, in
# the alerts; 93 cold on 2026-12-26: the answers to the store's forms are
# counted in one query; 94 cold on 2026-12-27: whether a sale put back has no
# receipt; 95 cold on 2026-12-30: whether the push subscriptions, a page of
# a feature that is off, hold rows); re-measure before raising.
WARM_BUDGET = 41
COLD_BUDGET = 95


@pytest.fixture
def client_():
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


def _count(client) -> int:
    with CaptureQueriesContext(connection) as queries_run:
        response = client.get(reverse("admin:index"))
    assert response.status_code == 200
    return len(queries_run.captured_queries)


def _seed(size: int) -> None:
    OrderFactory.create_batch(size, num_order_items=0)
    ProductFactory.create_batch(size, active=True, stock=3)
    # Pinned: the factory cycles statuses process-wide, so a one-review
    # seed had no NEW review (and no pending-reviews prefetch) whenever
    # earlier tests on the same worker left the cycle elsewhere.
    ProductReviewFactory.create_batch(size, status=ReviewStatus.NEW)
    ContactFactory.create_batch(size)


def test_the_period_switch_renders_as_links(client_):
    html = client_.get(
        reverse("admin:index"), {"period": "13w", "metric": "orders"}
    ).content.decode()
    for period in queries.PERIODS:
        assert f"period={period.key}" in html
    # One marked link per switch, in page order: the period switch (in
    # the page header) and then the chart's measure switch. Both keep
    # the other's choice in their links.
    marked = re.findall(
        r'href="\?period=(\w+)&amp;metric=(\w+)"\s+aria-current="true"', html
    )
    assert marked == [("13w", "orders"), ("13w", "orders")]


def test_the_footer_names_the_release(client_):
    assert settings.RELEASE_VERSION
    html = client_.get(reverse("admin:index")).content.decode()
    assert settings.RELEASE_VERSION in html


def test_budget(client_):
    _seed(3)
    cache.clear()
    assert _count(client_) <= COLD_BUDGET
    assert _count(client_) <= WARM_BUDGET


def test_the_cost_does_not_grow_with_the_data(client_):
    # The first request creates the tracked session (an INSERT; later
    # ones UPDATE it), which is not what this measures.
    client_.get(reverse("admin:index"))
    _seed(1)
    cache.clear()
    small = _count(client_)
    _seed(14)
    cache.clear()
    assert _count(client_) == small
