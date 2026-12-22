"""The unreferenced-files sweep, in two real store schemas.

A store's sweep deletes its own files only, counts its own rows and the
platform's, and keeps a file another store's text still shows. The main suite
has one schema for everything.
"""

from __future__ import annotations

import os
from datetime import timedelta
from io import StringIO

import pytest
from django.conf import settings as project_settings
from django.core.management import call_command
from django.db import connection
from django.utils import timezone
from django_tenants.utils import tenant_context

from core.models import UnreferencedFile
from core.unreferenced_files import SweepRefused, sweep
from tenant.models import Tenant
from texts.models import TextOverride

pytestmark = pytest.mark.django_db

OLD = "uploads/blog/old.png"


@pytest.fixture
def two_stores(mt_tenant, mt_tenant_b, tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    for tenant in (mt_tenant, mt_tenant_b):
        _upload(tenant)
    return mt_tenant, mt_tenant_b


def _path(tenant):
    return os.path.join(project_settings.MEDIA_ROOT, tenant.schema_name, OLD)


def _upload(tenant) -> None:
    path = _path(tenant)
    os.makedirs(os.path.dirname(path))
    with open(path, "wb") as handle:
        handle.write(b"picture")
    written = (timezone.now() - timedelta(days=400)).timestamp()
    os.utime(path, (written, written))


def _sweep_past_the_grace(tenant):
    with tenant_context(tenant):
        sweep(delete=True)
        UnreferencedFile.objects.filter(schema_name=tenant.schema_name).update(
            first_seen_at=timezone.now() - timedelta(days=61)
        )
        return sweep(delete=True)


def _name_in(tenant, text: str) -> None:
    with tenant_context(tenant):
        TextOverride.objects.create(
            namespace="n", key="k", language="el", value=text
        )


def test_a_sweep_deletes_only_its_own_stores_file(two_stores):
    first, second = two_stores
    with tenant_context(second):
        sweep(delete=True)

    assert _sweep_past_the_grace(first).deleted == 1

    assert not os.path.exists(_path(first))
    assert os.path.exists(_path(second))
    # The other store's own grace is still running.
    assert list(
        UnreferencedFile.objects.values_list("schema_name", flat=True).filter(
            schema_name=second.schema_name
        )
    ) == [second.schema_name]


def test_the_same_name_in_another_store_keeps_nothing_here(two_stores):
    first, second = two_stores
    _name_in(second, f"/media/{second.schema_name}/{OLD}")

    assert _sweep_past_the_grace(first).deleted == 1
    assert _sweep_past_the_grace(second).deleted == 0

    assert os.path.exists(_path(second))


def test_a_file_another_store_shows_is_kept(two_stores):
    first, second = two_stores
    _name_in(second, f"https://static.example/media/{first.schema_name}/{OLD}")

    result = _sweep_past_the_grace(first)

    assert (result.unreferenced, result.due, result.deleted) == (1, 0, 0)
    assert os.path.exists(_path(first))
    # Its grace starts again once that text goes.
    assert not UnreferencedFile.objects.filter(
        schema_name=first.schema_name
    ).exists()


def test_the_platforms_row_of_a_store_keeps_its_file(two_stores):
    first, _second = two_stores
    Tenant.objects.filter(pk=first.pk).update(store_name=f"Shop {OLD}")

    assert _sweep_past_the_grace(first).unreferenced == 0
    assert os.path.exists(_path(first))


def test_a_store_that_cannot_be_read_stops_the_others_deletion(two_stores):
    first, second = two_stores
    with connection.cursor() as cursor:
        cursor.execute(
            f'CREATE TABLE "{second.schema_name}".packed (contents bytea)'
        )

    with pytest.raises(SweepRefused, match="packed"):
        _sweep_past_the_grace(first)

    assert os.path.exists(_path(first))


def test_the_report_goes_through_every_store(two_stores):
    first, second = two_stores
    out = StringIO()

    call_command("report_unreferenced_files", "--all-tenants", stdout=out)

    report = out.getvalue()
    for tenant in (first, second):
        section = report.split(f">>> Tenant: {tenant.schema_name}\n")[1]
        assert section.startswith(
            "    uploads/blog: 1 of 1 file(s) unreferenced"
        )
    assert not UnreferencedFile.objects.exists()
