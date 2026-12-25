"""The warm-up of a server worker (``asgi.warm_up``) against real stores,
through the application production serves."""

from __future__ import annotations

import logging

import pytest
from django.db import DEFAULT_DB_ALIAS, connections
from django_tenants.utils import schema_context

from asgi import application, warm_up
from tenant.models import Tenant, TenantDomain

ACCESS_LOG = "core.middleware.access_log"


@pytest.mark.django_db
def test_a_store_with_no_content_answers_every_read(
    mt_tenant, monkeypatch, caplog
):
    domain = mt_tenant.get_primary_domain().domain
    monkeypatch.setattr(warm_up, "_store_host", lambda: domain)

    with caplog.at_level(logging.INFO):
        warm_up.warm_up(application, 60)

    assert [
        (record.fields["route"], record.fields["status"])
        for record in caplog.records
        if record.name == ACCESS_LOG
    ] == [
        ("api/v1/settings/public", 200),
        ("api/v1/product", 200),
        ("api/v1/blog/post", 200),
        ("api/v1/builder/published", 200),
    ]
    assert [
        record.levelname
        for record in caplog.records
        if record.name == "asgi.warm_up"
    ] == ["INFO"]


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

        assert warm_up._store_host() == first.get_primary_domain().domain

        Tenant.objects.filter(pk=first.pk).update(is_active=False)
        assert warm_up._store_host() == second.get_primary_domain().domain

        TenantDomain.objects.filter(tenant=second).update(is_primary=False)
        assert warm_up._store_host() is None
