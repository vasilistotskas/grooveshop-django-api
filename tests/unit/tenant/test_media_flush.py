"""Suspending (or destroying) a tenant flushes its media-stream cache.

Processed images are keyed by ``image:{schema}`` and live for their TTL
(180/360 days); the serve path never re-checks tenant existence. So a
suspension must actively evict them via media-stream's
``/admin/cache/flush-tenant`` — best-effort and off the critical path.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
import requests
from django.db import connection, transaction
from django.utils import timezone
from kombu.exceptions import OperationalError

from tenant.enum import SuspendedReason
from tenant.lifecycle import destroy_tenant, suspend_tenant
from tenant.media_flush import flush_media_files, flush_tenant_media
from tenant.models import Tenant, TenantDomain
from tenant.tasks import flush_tenant_media_task
from tests.utils.staff import store_tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def _configured(settings):
    settings.MEDIA_STREAM_INTERNAL_URL = "http://media-stream-service:80"
    settings.MEDIA_STREAM_INTERNAL_SECRET = "internal-secret"


#: Each flush, and what it posts.
FLUSHES = [
    pytest.param(
        lambda: flush_tenant_media("acme"),
        "flush-tenant",
        {"tenantSchema": "acme"},
        id="tenant",
    ),
    pytest.param(
        lambda: flush_media_files("acme", ("uploads/users/φ.png",)),
        "flush-files",
        {"tenantSchema": "acme", "files": ["uploads/users/φ.png"]},
        id="files",
    ),
]


@pytest.mark.parametrize(("flush", "route", "body"), FLUSHES)
class TestFlush:
    def test_posts_the_body_with_the_secret(
        self, _configured, flush, route, body
    ):
        response = requests.Response()
        response.status_code = 200
        with mock.patch(
            "tenant.media_flush.requests.post", return_value=response
        ) as post:
            assert flush() is True

        post.assert_called_once()
        assert post.call_args.args == (
            f"http://media-stream-service:80/admin/cache/{route}",
        )
        assert post.call_args.kwargs["json"] == body
        assert post.call_args.kwargs["headers"] == {
            "x-internal-secret": "internal-secret"
        }

    @pytest.mark.parametrize(
        "unset", ["MEDIA_STREAM_INTERNAL_URL", "MEDIA_STREAM_INTERNAL_SECRET"]
    )
    def test_skips_when_unconfigured(
        self, _configured, settings, flush, route, body, unset
    ):
        setattr(settings, unset, "")
        with mock.patch("tenant.media_flush.requests.post") as post:
            assert flush() is False
            post.assert_not_called()

    def test_raises_for_task_retry(self, _configured, flush, route, body):
        unfinished = requests.Response()
        unfinished.status_code = 503
        with mock.patch(
            "tenant.media_flush.requests.post",
            side_effect=[requests.ConnectionError("down"), unfinished],
        ):
            with pytest.raises(requests.ConnectionError):
                flush()
            with pytest.raises(requests.HTTPError):
                flush()


@pytest.mark.parametrize(
    ("flush", "seconds"),
    [
        # The sweep of the largest store takes over a minute: a caller that
        # gives up first sweeps it again and never gets to purge Cloudflare.
        (lambda: flush_tenant_media("acme"), 300.0),
        (lambda: flush_media_files("acme", ["uploads/users/a.png"]), 15.0),
    ],
    ids=["tenant", "files"],
)
def test_waits_as_long_as_the_flush_may_take(_configured, flush, seconds):
    response = requests.Response()
    response.status_code = 200
    with mock.patch(
        "tenant.media_flush.requests.post", return_value=response
    ) as post:
        flush()

    assert post.call_args.kwargs["timeout"] == (5.0, seconds)


class TestSuspendDispatchesFlush:
    def test_suspend_dispatches_media_flush(self):

        tenant = store_tenant("media_flush_tenant")
        with mock.patch(
            "tenant.tasks.flush_tenant_media_task.apply_async"
        ) as dispatch:
            assert (
                suspend_tenant(tenant, reason=SuspendedReason.BILLING) is True
            )
        dispatch.assert_called_once()
        assert dispatch.call_args.kwargs["args"] == ["media_flush_tenant", []]

    def test_the_flush_is_queued_only_once_the_suspension_commits(
        self, monkeypatch
    ):
        """media-stream re-reads the tenant feed when the flush reaches
        it, so a task that ran before the commit would read the store as
        still active and keep serving it until the next poll."""

        tenant = store_tenant("media_flush_on_commit")
        pending = []
        monkeypatch.setattr(
            transaction,
            "on_commit",
            lambda func, using=None, robust=False: pending.append(func),
        )

        with mock.patch(
            "tenant.tasks.flush_tenant_media_task.apply_async"
        ) as dispatch:
            suspend_tenant(tenant, reason=SuspendedReason.MANUAL)
            dispatch.assert_not_called()

            for func in pending:
                func()

        dispatch.assert_called_once()
        assert dispatch.call_args.kwargs["args"][0] == "media_flush_on_commit"
        assert dispatch.call_args.kwargs["headers"]["_schema_name"] == "public"

    def test_noop_resuspend_does_not_dispatch(self):

        tenant = store_tenant("media_flush_resuspend")
        suspend_tenant(tenant, reason=SuspendedReason.MANUAL)
        # Already suspended — a second call is a no-op and must not flush.
        with mock.patch(
            "tenant.tasks.flush_tenant_media_task.apply_async"
        ) as dispatch:
            assert (
                suspend_tenant(tenant, reason=SuspendedReason.BILLING) is False
            )
        dispatch.assert_not_called()

    def test_dispatch_failure_does_not_break_suspend(self):

        tenant = store_tenant("media_flush_broker_down")
        with mock.patch(
            "tenant.tasks.flush_tenant_media_task.apply_async",
            side_effect=OperationalError("broker down"),
        ):
            # Suspension still succeeds despite the dispatch failing.
            assert suspend_tenant(tenant, reason=SuspendedReason.MANUAL) is True
        tenant.refresh_from_db()
        assert tenant.is_active is False


PLAN = [{"zone_id": "a" * 32, "prefixes": ["assets.example/m/acme/"]}]


class TestFlushTaskPurgesTheEdgeAfterTheFlush:
    def test_the_edge_is_purged_only_after_media_stream_flushed(self):

        order = []
        with (
            mock.patch(
                "tenant.media_flush.flush_tenant_media",
                side_effect=lambda schema: order.append("flush") or True,
            ),
            mock.patch(
                "core.cache.edge.purge_media",
                side_effect=lambda schema, plan: order.append("purge"),
            ) as purge,
        ):
            result = flush_tenant_media_task.run("acme", PLAN)

        assert order == ["flush", "purge"]
        purge.assert_called_once_with("acme", PLAN)
        assert result == {"flushed": True, "edge_zones": 1}

    def test_a_failed_flush_never_reaches_the_edge(self):

        with (
            mock.patch(
                "tenant.media_flush.flush_tenant_media",
                side_effect=requests.ConnectionError("down"),
            ),
            mock.patch("core.cache.edge.purge_media") as purge,
            pytest.raises(requests.RequestException),
        ):
            flush_tenant_media_task.run("acme", PLAN)
        purge.assert_not_called()

    def test_a_task_dispatched_without_a_plan_still_flushes(self):

        with (
            mock.patch(
                "tenant.media_flush.flush_tenant_media", return_value=False
            ),
            mock.patch("core.cache.edge.purge_media") as purge,
        ):
            result = flush_tenant_media_task.run("acme")
        purge.assert_called_once_with("acme", [])
        assert result == {"flushed": False, "edge_zones": 0}


class TestLifecyclePlansTheEdgePurge:
    @pytest.fixture(autouse=True)
    def _platform(self, settings):
        settings.CLOUDFLARE_PLATFORM_ZONE_NAME = "grooveshop.space"
        settings.CLOUDFLARE_PLATFORM_ZONE_ID = "a" * 32
        settings.CLOUDFLARE_PLATFORM_API_TOKEN = "platform-token"
        settings.MEDIA_STREAM_BASE_URL = "https://assets.grooveshop.space"

    def test_suspend_hands_the_task_zone_ids_never_a_token(self):

        tenant = store_tenant(
            "edge_suspend",
            cloudflare_zone_id="b" * 32,
            cloudflare_api_token="own-token-secret",
        )
        # An own-domain assets host, so the tenant's own zone (whose token
        # must stay out of the broker) is part of the plan.
        TenantDomain.objects.create(
            domain="assets.shop.example", tenant=tenant, is_primary=False
        )
        with mock.patch(
            "tenant.tasks.flush_tenant_media_task.apply_async"
        ) as dispatch:
            suspend_tenant(tenant, reason=SuspendedReason.BILLING)

        schema, plan = dispatch.call_args.kwargs["args"]
        assert schema == "edge_suspend"
        assert plan[0] == {
            "zone_id": "a" * 32,
            "prefixes": [
                "assets.grooveshop.space/media_stream-image/media/edge_suspend/"
            ],
        }
        assert plan[1]["zone_id"] == "b" * 32
        assert plan[1]["prefixes"] == [
            "assets.shop.example/media_stream-image/media/edge_suspend/"
        ]
        # The own zone's token rides along only as the stored ciphertext.
        assert plan[1]["token_ciphertext"]
        assert "own-token-secret" not in repr(dispatch.call_args)

    def test_a_failing_plan_query_does_not_abort_the_destroy(self):
        """The plan runs inside destroy_tenant's transaction; a query error
        there must cost only the edge purge, not the destroy."""

        tenant = store_tenant(
            "edge_plan_fails",
            is_active=False,
            suspended_at=timezone.now() - timedelta(hours=25),
        )

        def failing_plan(_tenant):
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM table_that_does_not_exist")

        with (
            mock.patch(
                "core.cache.edge.tenant_media_purges", side_effect=failing_plan
            ),
            mock.patch(
                "tenant.tasks.flush_tenant_media_task.apply_async"
            ) as dispatch,
            mock.patch.object(Tenant, "delete", autospec=True),
            mock.patch("tenant.offboarding.purge_search_indexes"),
            mock.patch("tenant.offboarding.purge_tenant_files"),
        ):
            destroy_tenant(tenant)

        dispatch.assert_called_once()
        assert dispatch.call_args.kwargs["args"] == ["edge_plan_fails", []]

    def test_destroy_plans_before_the_row_and_its_domains_are_gone(self):

        tenant = store_tenant(
            "edge_destroy",
            is_active=False,
            suspended_at=timezone.now() - timedelta(hours=25),
        )
        TenantDomain.objects.create(
            domain="assets.edge-destroy.grooveshop.space",
            tenant=tenant,
            is_primary=False,
        )
        with (
            mock.patch(
                "tenant.tasks.flush_tenant_media_task.apply_async"
            ) as dispatch,
            mock.patch.object(
                Tenant,
                "delete",
                autospec=True,
                side_effect=lambda t, **kw: t.domains.all().delete(),
            ),
            mock.patch("tenant.offboarding.purge_search_indexes"),
            mock.patch("tenant.offboarding.purge_tenant_files"),
        ):
            destroy_tenant(tenant)

        assert not TenantDomain.objects.filter(tenant=tenant).exists()
        _schema, plan = dispatch.call_args.kwargs["args"]
        assert plan[0]["prefixes"] == [
            "assets.edge-destroy.grooveshop.space/media_stream-image/media/edge_destroy/",
            "assets.grooveshop.space/media_stream-image/media/edge_destroy/",
        ]

    def test_an_unplannable_row_does_not_stop_the_suspension(self):

        tenant = store_tenant("edge_unplannable")
        with (
            mock.patch(
                "core.cache.edge.tenant_media_purges",
                side_effect=RuntimeError("boom"),
            ),
            mock.patch(
                "tenant.tasks.flush_tenant_media_task.apply_async"
            ) as dispatch,
        ):
            assert suspend_tenant(tenant, reason=SuspendedReason.MANUAL) is True
        dispatch.assert_called_once()
        assert dispatch.call_args.kwargs["args"] == ["edge_unplannable", []]
