"""Catalogue files, in two real store schemas.

A job, its file and its products are one store's: another store's staff find
no such file, and the nightly sweep of one store deletes nothing of the
other. The main suite has no tenant schemas.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone, translation
from django_tenants.test.client import TenantClient
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)

from product.catalogue import imports
from product.enum.catalogue import CatalogueFileFormat, CatalogueJobStatus
from product.factories.product import ProductFactory
from product.models import CatalogueJob, Product
from product.tasks import (
    apply_catalogue_import,
    check_catalogue_import,
    cleanup_catalogue_files,
    export_catalogue,
)
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from user.models import UserAccount

pytestmark = pytest.mark.django_db


@pytest.fixture
def two_stores(mt_tenant, mt_tenant_b, settings, tmp_path):
    settings.PRIVATE_MEDIA_ROOT = str(tmp_path)
    yield mt_tenant, mt_tenant_b

    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            CatalogueJob.objects.all().delete()
            Product.objects.filter(sku__startswith="mt-export").delete()


@pytest.fixture
def staff(two_stores):
    with schema_context(get_public_schema_name()):
        user = UserAccount.objects.create(
            email="mt-export@example.com", username="mtexport", is_staff=True
        )
        for tenant in two_stores:
            UserTenantMembership.objects.create(
                user=user, tenant=tenant, role=TenantMembershipRole.OWNER
            )
    return user


def exported(tenant, staff) -> CatalogueJob:
    with tenant_context(tenant):
        product = ProductFactory(sku=f"mt-export-{tenant.schema_name}")
        job = CatalogueJob.objects.create(
            kind="EXPORT",
            file_format=CatalogueFileFormat.CSV,
            language="en",
            with_cost_price=False,
            product_ids=[product.pk],
            requested_by_id=staff.pk,
        )
    export_catalogue.apply(
        args=[job.pk], headers={"_schema_name": tenant.schema_name}
    ).get()
    with tenant_context(tenant):
        job.refresh_from_db()
    assert job.status == CatalogueJobStatus.READY
    return job


def download(tenant, staff, job: CatalogueJob):
    client = TenantClient(tenant)
    with schema_context(tenant.schema_name):
        client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)
    with translation.override("en"):
        url = reverse("admin:product_cataloguejob_download", args=[job.uuid])
    return client.get(url)


def test_a_file_is_found_in_its_own_store_alone(two_stores, staff):
    first, second = two_stores
    job = exported(first, staff)

    own = download(first, staff, job)
    content = b"".join(own.streaming_content).decode("utf-8-sig")
    other = download(second, staff, job)

    assert own.status_code == 200
    assert '"mt-export-mt_smoke"' in content
    assert other.status_code == 404


def test_a_sweep_deletes_its_own_stores_files_alone(
    two_stores, staff, tmp_path
):
    written = [exported(tenant, staff) for tenant in two_stores]
    for tenant in two_stores:
        with tenant_context(tenant):
            CatalogueJob.objects.update(
                expires_at=timezone.now() - timedelta(days=1)
            )

    cleanup_catalogue_files.apply(
        headers={"_schema_name": two_stores[0].schema_name}
    ).get()

    left = [path for path in Path(tmp_path).rglob("*") if path.is_file()]
    assert left == [
        tmp_path
        / two_stores[1].schema_name
        / "catalogue"
        / f"{written[1].uuid}.csv"
    ]


def test_two_stores_import_the_same_codes(two_stores, staff):
    """Each store's file changes its own product, both at the same time."""
    started = []
    for number, tenant in enumerate(two_stores, start=1):
        with tenant_context(tenant):
            ProductFactory(sku="mt-export-same", mpn="")
            job = imports.request_import(
                staff,
                ContentFile(f"sku;mpn\nmt-export-same;M{number}\n".encode()),
                may_set_cost=False,
                language="en",
            )
        started.append((tenant, job))
    for task in (check_catalogue_import, apply_catalogue_import):
        for tenant, job in started:
            task.apply(
                args=[job.pk], headers={"_schema_name": tenant.schema_name}
            ).get()
            if task is check_catalogue_import:
                with tenant_context(tenant):
                    imports.start_applying(
                        job.pk, staff, skip_errors=False, may_set_cost=False
                    )

    found = []
    for tenant, job in started:
        with tenant_context(tenant):
            job.refresh_from_db()
            assert job.status == CatalogueJobStatus.DONE
            found.append(Product.objects.get(sku="mt-export-same").mpn)
    assert found == ["M1", "M2"]
