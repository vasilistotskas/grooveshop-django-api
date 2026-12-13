"""Integration tests for ``PUT /api/v1/internal/releases/sync``."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from releases.enum import Area, Audience, Environment, Kind, Service
from releases.models import Release, WhatsNewEntry
from releases.sync import INTERNAL_RELEASES_SYNC_PATH
from tenant.internal import InternalRoutesMiddleware


def _entry(
    *,
    entry_id: str = "backend/new-orders-filter",
    release: str = "backend",
    kind: str = "new",
    area: str = "sales",
    audience: str = "staff",
    feature: str | None = None,
    guide: str = "/admin/sales/orders",
    el_title: str = "Νέο φίλτρο παραγγελιών",
    el_body: str = "Μπορείτε πλέον να φιλτράρετε τις παραγγελίες.",
    en_title: str = "New orders filter",
    en_body: str = "You can now filter orders.",
) -> dict:
    return {
        "id": entry_id,
        "release": release,
        "kind": kind,
        "area": area,
        "audience": audience,
        "feature": feature,
        "guide": guide,
        "el": {"title": el_title, "body": el_body},
        "en": {"title": en_title, "body": en_body},
    }


def _batch(
    *,
    environment: str = "production",
    services: dict | None = None,
    entries: list[dict] | None = None,
) -> dict:
    return {
        "environment": environment,
        "services": services
        if services is not None
        else {"backend": {"tag": "v3.298.0", "notes": "Release 3.298.0"}},
        "entries": entries if entries is not None else [_entry()],
    }


def _put_sync(client, payload: dict, *, token: str | None = "sync-secret"):
    headers = {}
    if token is not None:
        headers["X-Internal-Token"] = token
    return client.put(
        INTERNAL_RELEASES_SYNC_PATH,
        data=json.dumps(payload),
        content_type="application/json",
        headers=headers,
    )


@pytest.mark.django_db
class TestReleasesSyncIngest:
    @pytest.fixture(autouse=True)
    def _configure_secret(self, settings):
        settings.RELEASES_SYNC_SECRET = "sync-secret"

    def test_valid_batch_creates_releases_and_bilingual_entries(self, client):
        response = _put_sync(client, _batch())

        assert response.status_code == 204
        release = Release.objects.get(
            environment=Environment.PRODUCTION,
            service=Service.BACKEND,
            tag="v3.298.0",
        )
        assert release.notes == "Release 3.298.0"

        entry = WhatsNewEntry.objects.get(
            environment=Environment.PRODUCTION,
            entry_id="backend/new-orders-filter",
        )
        assert entry.release == release
        assert entry.kind == Kind.NEW
        assert entry.area == Area.SALES
        assert entry.audience == Audience.STAFF
        assert entry.feature == ""
        assert entry.guide == "/admin/sales/orders"
        assert entry.withdrawn_at is None

        # Verify BOTH languages are stored explicitly (no parler fallback).
        translations = {
            t.language_code: (t.title, t.body) for t in entry.translations.all()
        }
        assert translations == {
            "el": (
                "Νέο φίλτρο παραγγελιών",
                "Μπορείτε πλέον να φιλτράρετε τις παραγγελίες.",
            ),
            "en": ("New orders filter", "You can now filter orders."),
        }

    def test_missing_language_returns_422_and_applies_nothing(self, client):
        bad = _entry(entry_id="backend/bad-entry")
        del bad["en"]
        payload = _batch(
            entries=[
                _entry(entry_id="backend/good-entry"),
                bad,
            ]
        )

        response = _put_sync(client, payload)

        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "invalid_entry"
        assert body["entry"] == "backend/bad-entry"
        assert Release.objects.count() == 0
        assert WhatsNewEntry.objects.count() == 0

    def test_unknown_feature_returns_422_and_applies_nothing(self, client):
        payload = _batch(
            entries=[
                _entry(
                    entry_id="backend/bad-feature",
                    feature="nonexistent_feature",
                )
            ]
        )

        response = _put_sync(client, payload)

        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "invalid_entry"
        assert body["entry"] == "backend/bad-feature"
        assert WhatsNewEntry.objects.count() == 0

    @override_settings(SYSTEM_ENV="production")
    def test_mismatched_environment_returns_422_and_applies_nothing(
        self, client
    ):
        response = _put_sync(client, _batch(environment="staging"))

        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "invalid_entry"
        assert body["entry"] is None
        assert Release.objects.count() == 0

    def test_existing_entry_updates_text_and_keeps_published_at(self, client):
        t0 = timezone.now() - timedelta(days=2)
        t1 = timezone.now() - timedelta(days=1)

        with patch("releases.sync.timezone.now", return_value=t0):
            assert _put_sync(client, _batch()).status_code == 204

        first_release = Release.objects.get(tag="v3.298.0")
        assert first_release.live_since == t0

        updated_batch = _batch(
            services={"backend": {"tag": "v3.299.0", "notes": "Next"}},
            entries=[
                _entry(
                    kind="improved",
                    en_title="Updated orders filter",
                    el_title="Ενημερωμένο φίλτρο παραγγελιών",
                )
            ],
        )
        with patch("releases.sync.timezone.now", return_value=t1):
            assert _put_sync(client, updated_batch).status_code == 204

        entry = WhatsNewEntry.objects.get(entry_id="backend/new-orders-filter")
        assert entry.published_at == t0
        assert entry.release == first_release
        assert entry.kind == Kind.IMPROVED
        translations = {
            t.language_code: t.title for t in entry.translations.all()
        }
        assert translations == {
            "el": "Ενημερωμένο φίλτρο παραγγελιών",
            "en": "Updated orders filter",
        }

    def test_an_unchanged_sync_writes_no_entry_or_translation(self, client):
        # The recorder sends the full state every five minutes: an entry
        # that did not change must not be rewritten.
        assert _put_sync(client, _batch()).status_code == 204

        with CaptureQueriesContext(connection) as queries:
            assert _put_sync(client, _batch()).status_code == 204

        writes = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].lstrip().upper().startswith(("UPDATE", "INSERT"))
            and "releases_" in query["sql"]
        ]
        assert writes == []

    def test_withdrawal_sets_withdrawn_at_once_and_return_clears_it(
        self, client
    ):
        t0 = timezone.now() - timedelta(hours=4)
        t1 = timezone.now() - timedelta(hours=3)
        t2 = timezone.now() - timedelta(hours=2)
        t3 = timezone.now() - timedelta(hours=1)

        with patch("releases.sync.timezone.now", return_value=t0):
            assert _put_sync(client, _batch()).status_code == 204

        # Absent in batch 2 -> withdrawn_at = t1
        with patch("releases.sync.timezone.now", return_value=t1):
            assert _put_sync(client, _batch(entries=[])).status_code == 204

        entry = WhatsNewEntry.objects.get(entry_id="backend/new-orders-filter")
        assert entry.withdrawn_at == t1

        # Still absent in batch 3 -> withdrawn_at stays t1 (set once)
        with patch("releases.sync.timezone.now", return_value=t2):
            assert _put_sync(client, _batch(entries=[])).status_code == 204

        entry.refresh_from_db()
        assert entry.withdrawn_at == t1

        # Returns in batch 4 -> withdrawn_at cleared, published_at kept at t0
        with patch("releases.sync.timezone.now", return_value=t3):
            assert _put_sync(client, _batch()).status_code == 204

        entry.refresh_from_db()
        assert entry.withdrawn_at is None
        assert entry.published_at == t0


@pytest.mark.django_db
class TestReleasesSyncAuthAndMiddleware:
    @pytest.mark.parametrize(
        ("secret", "token"),
        [
            ("sync-secret", None),
            ("sync-secret", ""),
            ("sync-secret", "wrong-secret"),
            ("sync-secret", "\xff"),
            ("", "sync-secret"),
            ("", ""),
        ],
    )
    def test_invalid_or_disabled_secret_returns_404(
        self, client, secret, token
    ):
        with override_settings(RELEASES_SYNC_SECRET=secret):
            response = _put_sync(client, _batch(), token=token)

        assert response.status_code == 404
        assert response.json() == {"detail": "Not found.", "code": "not_found"}
        assert Release.objects.count() == 0

    @override_settings(RELEASES_SYNC_SECRET="mw-secret")
    def test_pre_tenant_middleware_answers_cluster_internal_host(self):
        middleware = InternalRoutesMiddleware(
            lambda _request: HttpResponse(status=500)
        )
        factory = RequestFactory()
        body = json.dumps(_batch())

        denied = middleware(
            factory.put(
                INTERNAL_RELEASES_SYNC_PATH,
                data=body,
                content_type="application/json",
                HTTP_HOST="backend-service",
            )
        )
        assert denied.status_code == 404

        allowed = middleware(
            factory.put(
                INTERNAL_RELEASES_SYNC_PATH,
                data=body,
                content_type="application/json",
                HTTP_HOST="backend-service",
                HTTP_X_INTERNAL_TOKEN="mw-secret",
            )
        )
        assert allowed.status_code == 204
        assert WhatsNewEntry.objects.filter(
            entry_id="backend/new-orders-filter"
        ).exists()
