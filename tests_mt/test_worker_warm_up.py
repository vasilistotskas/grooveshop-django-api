"""The warm-up of a server worker (``asgi.warm_up``) against real stores,
through the application production serves."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import DEFAULT_DB_ALIAS, connection, connections
from django_tenants.utils import schema_context
from extra_settings.models import Setting

from asgi import application, warm_up
from tenant.features import effective_features
from tenant.models import Tenant, TenantDomain
from tenant.permissions import REFUSED_MESSAGE
from tests.utils.store_settings import switch_store_settings

ACCESS_LOG = "core.middleware.access_log"

SETTINGS = ("api/v1/settings/public", 200)
CATALOGUE = [("api/v1/product", 200), ("api/v1/product/<int:pk>", 404)]
REVIEWS = ("api/v1/product/<int:pk>/reviews", 404)
BLOG = [
    ("api/v1/blog/post", 200),
    ("api/v1/blog/post/<int:pk>", 404),
    ("api/v1/blog/post/<int:pk>/related_posts", 404),
]
COMMENTS = ("api/v1/blog/post/<int:pk>/comments", 404)
PAGES = ("api/v1/builder/published", 200)

SWITCHES = (
    "CATALOGUE_ENABLED",
    "PRODUCT_REVIEWS_ENABLED",
    "BLOG_COMMENTS_ENABLED",
    "CUSTOMER_ACCOUNTS_ENABLED",
)


def commit(change: Callable[[], None]) -> None:
    """Runs ``change`` on a connection of its own, outside the test's
    transaction: the application answers on threads that see nothing of it."""

    def run() -> None:
        try:
            change()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as thread:
        thread.submit(run).result()


@pytest.fixture
def store(db, mt_tenant) -> Iterator[Tenant]:
    """The lane's store with every switch on, put back at the end."""
    row = Tenant.objects.filter(pk=mt_tenant.pk)
    blog_enabled = row.get().blog_enabled
    with schema_context(mt_tenant.schema_name):
        before = list(Setting.objects.filter(name__in=SWITCHES))

    def switch_on() -> None:
        row.update(blog_enabled=True)
        with schema_context(mt_tenant.schema_name):
            switch_store_settings(**dict.fromkeys(SWITCHES, True))

    def put_back() -> None:
        row.update(blog_enabled=blog_enabled)
        with schema_context(mt_tenant.schema_name):
            for setting in Setting.objects.filter(name__in=SWITCHES):
                setting.delete()
            for setting in before:
                setting.save(force_insert=True)

    try:
        commit(switch_on)
        yield mt_tenant
    finally:
        commit(put_back)


async def lists_name_a_row(scope, receive, send) -> None:
    """The application, whose empty lists name a row that does not exist, so
    the warm-up goes on to the details. Their gates refuse before the row is
    looked up; past them the answer is a plain 404."""

    async def send_with_a_row(message) -> None:
        if message["type"] == "http.response.body":
            message = {**message, "body": b'{"results": [{"id": 1}]}'}
        await send(message)

    is_list = scope["path"] in ("/api/v1/product", "/api/v1/blog/post")
    await application(scope, receive, send_with_a_row if is_list else send)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("off", "answers"),
    [
        pytest.param(
            None,
            [SETTINGS, *CATALOGUE, REVIEWS, *BLOG, COMMENTS, PAGES],
            id="nothing off",
        ),
        pytest.param(
            "CATALOGUE_ENABLED",
            [SETTINGS, *BLOG, COMMENTS, PAGES],
            id="catalogue off",
        ),
        pytest.param(
            "PRODUCT_REVIEWS_ENABLED",
            [SETTINGS, *CATALOGUE, *BLOG, COMMENTS, PAGES],
            id="reviews off",
        ),
        pytest.param(
            "blog_enabled",
            [SETTINGS, *CATALOGUE, REVIEWS, PAGES],
            id="blog off",
        ),
        pytest.param(
            "BLOG_COMMENTS_ENABLED",
            [SETTINGS, *CATALOGUE, REVIEWS, *BLOG, PAGES],
            id="comments off",
        ),
        pytest.param(
            "CUSTOMER_ACCOUNTS_ENABLED",
            [SETTINGS, *CATALOGUE, *BLOG, PAGES],
            id="customer accounts off",
        ),
    ],
)
def test_a_feature_the_store_has_off_is_not_asked(
    store, off, answers, monkeypatch, caplog
):
    """A refusal pages (``GrooveShopFeatureGateRefused``)."""

    def switch_off() -> None:
        if off == "blog_enabled":
            Tenant.objects.filter(pk=store.pk).update(blog_enabled=False)
        elif off:
            with schema_context(store.schema_name):
                switch_store_settings(**{off: False})

    commit(switch_off)
    # The oldest store is the lane's seeded one, not this test's.
    monkeypatch.setattr(
        Tenant.objects,
        "active",
        lambda: Tenant.objects.filter(pk=store.pk),
    )

    with caplog.at_level(logging.INFO):
        warm_up.warm_up(lists_name_a_row, 60)

    assert REFUSED_MESSAGE not in caplog.messages
    assert [
        (record.fields["route"], record.fields["status"])
        for record in caplog.records
        if record.name == ACCESS_LOG
    ] == answers


@pytest.mark.django_db
def test_the_store_is_the_oldest_active_one_with_a_domain(
    mt_tenant, mt_tenant_b, monkeypatch
):
    # The connection holds the test's transaction.
    monkeypatch.setattr(connections[DEFAULT_DB_ALIAS], "close", lambda: None)
    with schema_context("public"):
        others = Tenant.objects.stores().exclude(
            pk__in=[mt_tenant.pk, mt_tenant_b.pk]
        )
        others.update(is_active=False)
        first, second = sorted([mt_tenant, mt_tenant_b], key=lambda t: t.pk)

        assert warm_up._store() == (
            first.get_primary_domain().domain,
            effective_features(first),
        )

        Tenant.objects.filter(pk=first.pk).update(is_active=False)
        assert warm_up._store() == (
            second.get_primary_domain().domain,
            effective_features(second),
        )

        TenantDomain.objects.filter(tenant=second).update(is_primary=False)
        assert warm_up._store() is None
