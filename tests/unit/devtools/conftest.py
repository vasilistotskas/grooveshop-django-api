"""Fixtures the demo-store and demo-account tests share."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from unittest import mock

import pytest
from django.conf import settings
from django.db import transaction
from django.test import TestCase
from django.utils import translation

from devtools.demo_store import catalogue
from tenant.models import Tenant, TenantDomain
from tests.utils.staff import bind_store_tenant, unbind_store_tenant


@contextmanager
def _demo_store():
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
    try:
        yield tenant
    finally:
        unbind_store_tenant(previous)


@pytest.fixture
def demo_tenant(db):
    with _demo_store() as tenant:
        yield tenant


@contextmanager
def seeded_demo_store(django_db_blocker, *steps: Callable[[], object]):
    """A demo store seeded once for a class of tests, yielding the last
    step's report.

    The catalogue's *steps* run in order, with no file written, inside a
    transaction the class's tests share: each runs in a savepoint of it, so
    what one changes the next does not see. For a class-scoped fixture of
    tests that read the store or run a step again.
    """
    with (
        django_db_blocker.unblock(),
        transaction.atomic(),
        _demo_store(),
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setattr(catalogue, "ensure_assets", lambda keys: {})
        patch.setattr(
            catalogue, "ensure_asset", lambda key: f"uploads/{key}.avif"
        )
        patch.setattr(
            catalogue, "storage_name", lambda key: f"uploads/{key}.avif"
        )
        # What the function-scoped fixtures of the suite give a test, for
        # the rows written before the first one starts.
        with (
            translation.override(settings.LANGUAGE_CODE),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            *_, report = [step() for step in steps]
        yield report
        transaction.set_rollback(True)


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
