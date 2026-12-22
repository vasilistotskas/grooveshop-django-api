"""Fixtures the demo-store and demo-account tests share."""

from __future__ import annotations

from unittest import mock

import pytest

from tenant.models import Tenant, TenantDomain
from tests.utils.staff import bind_store_tenant, unbind_store_tenant


@pytest.fixture
def demo_tenant(db):
    tenant = Tenant(
        schema_name="seed_demo",
        name="Seed Demo",
        slug="seed-demo",
        owner_email="owner-seed-demo@example.com",
        is_demo=True,
    )
    tenant.auto_create_schema = False
    tenant.save()
    TenantDomain.objects.create(
        domain="demo.example.test", tenant=tenant, is_primary=True
    )
    TenantDomain.objects.create(
        domain="api.demo.example.test", tenant=tenant, is_primary=False
    )
    # The seeder resolves its tenant from the schema it runs in, and
    # enters `schema_context`, whose exit restores the connection via
    # `set_tenant(previous)` — so bind through the django-tenants API.
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture
def no_pdf_engine():
    """The invoice renderer needs the system libraries WeasyPrint wraps,
    which a developer machine may not have. Everything around the render
    (numbering, snapshots, the context) still runs for real."""
    with mock.patch(
        "order.accounting.receipt_render.render_pdf_bytes",
        return_value=b"%PDF-1.4 demo",
    ):
        yield
