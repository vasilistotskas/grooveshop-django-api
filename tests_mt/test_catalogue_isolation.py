"""Catalogue files, in two real store schemas.

A job, its file and its products are one store's: another store's staff find
no such file, and the nightly sweep of one store deletes nothing of the
other. The main suite has no tenant schemas.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from unittest import mock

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

from core.db.locks import held_if_free
from product.catalogue import fetching, imports
from product.enum.catalogue import CatalogueFileFormat, CatalogueJobStatus
from product.factories.product import ProductFactory
from product.models import (
    CatalogueImport,
    CatalogueJob,
    Product,
    ProductCategory,
)
from product.tasks import (
    apply_catalogue_import,
    check_catalogue_import,
    cleanup_catalogue_files,
    export_catalogue,
)
from tag.models.tag import Tag
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from tests.integration.product.catalogue.sites import (
    A,
    Sites,
    file_of,
    picture,
)
from tests.utils.concurrency import in_thread
from user.models import UserAccount
from vat.models import Vat

pytestmark = pytest.mark.django_db


@pytest.fixture
def two_stores(mt_tenant, mt_tenant_b, settings, tmp_path):
    settings.PRIVATE_MEDIA_ROOT = str(tmp_path)
    yield mt_tenant, mt_tenant_b

    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            CatalogueJob.objects.all().delete()
            Product.objects.filter(sku__startswith="mt-export").delete()
            ProductCategory.objects.filter(slug__startswith="mt-").delete()
            Tag.objects.filter(translations__label="MT νέο").delete()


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
                publish_new=False,
                create_names=False,
                create_structure=False,
                replace_pictures=False,
                refetch_pictures=False,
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


def test_one_store_waits_while_another_ones_file_is_checked(
    two_stores, staff, monkeypatch
):
    """The turn is the platform's: the second store's task ends at once and
    comes back, and its file is checked when the first one's is done."""
    first, second = two_stores
    with tenant_context(second):
        ProductFactory(sku="mt-export-turn", mpn="")
        job = imports.request_import(
            staff,
            ContentFile(b"sku;mpn\nmt-export-turn;M\n"),
            may_set_cost=False,
            language="en",
            publish_new=False,
            create_names=False,
            create_structure=False,
            replace_pictures=False,
            refetch_pictures=False,
        )

    def ask() -> tuple[list, str]:
        """What the task of the second store queues, and its job's status."""
        with mock.patch("product.tasks.dispatch_on_commit") as dispatch:
            check_catalogue_import.apply(
                args=[job.pk],
                headers={"_schema_name": second.schema_name},
                throw=True,
            ).get()
        with tenant_context(second):
            job.refresh_from_db()
        return [call.args[1] for call in dispatch.call_args_list], job.status

    reading, done = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def the_first_is_checked() -> None:
        with tenant_context(first):
            imports.check(1)

    def reads(_job_id: int) -> bool:
        reading.set()
        return done.wait(30)

    # A session of its own sees no row of this test, so it only holds what a
    # check holds.
    monkeypatch.setattr(imports, "_check", reads)
    other = in_thread(the_first_is_checked, failures)
    assert reading.wait(30), failures
    monkeypatch.undo()

    assert ask() == ([[job.pk]], CatalogueJobStatus.PENDING)
    done.set()
    other.finish(30)

    assert failures == []
    assert ask() == ([], CatalogueJobStatus.REVIEW)


def test_two_stores_make_their_own_names(two_stores, staff):
    """The same new product in two stores: each gets its own category and
    tag, and the tag hangs on the product in either (the id of a content type
    is another in each store)."""
    content = (
        "sku;name_el;price;vat;category;tags\n"
        "mt-export-new;Νέο;10;24;MT Νέα;MT νέο\n"
    ).encode()
    found = []
    for number, tenant in enumerate(two_stores):
        with tenant_context(tenant):
            Vat.objects.get_or_create(value=24)
            # So that the ids of the two stores part.
            for spare in range(number):
                ProductCategory.objects.create(slug=f"mt-spare-{spare}")
            imports.request_import(
                staff,
                ContentFile(content),
                may_set_cost=False,
                language="en",
                publish_new=False,
                create_names=True,
                create_structure=True,
                replace_pictures=False,
                refetch_pictures=False,
            )
    for tenant in two_stores:
        with tenant_context(tenant):
            job = CatalogueJob.objects.latest("pk")
        # The names are made by the first run of Apply and the rows by the next.
        for task in (
            check_catalogue_import,
            apply_catalogue_import,
            apply_catalogue_import,
        ):
            task.apply(
                args=[job.pk], headers={"_schema_name": tenant.schema_name}
            ).get()
            if task is check_catalogue_import:
                with tenant_context(tenant):
                    imports.start_applying(
                        job.pk, staff, skip_errors=False, may_set_cost=False
                    )
        with tenant_context(tenant):
            job.refresh_from_db()
            assert job.status == CatalogueJobStatus.DONE
            product = Product.objects.get(sku="mt-export-new")
            [item] = product.tags.all()
            found.append(
                (
                    product.category.translations.get().name,
                    item.tag.translations.get().label,
                    item.content_type.model,
                    ProductCategory.objects.filter(
                        translations__name="MT Νέα"
                    ).count(),
                )
            )
    assert found == [("MT Νέα", "MT νέο", "product", 1)] * 2


def test_an_undo_is_of_its_own_store(two_stores, staff):
    """The same import in two stores, and the undo of the first: the ids of
    their jobs, rows and stock logs are the same."""
    content = b"sku;stock\nmt-export-undo;20\n"
    jobs = []
    for tenant in two_stores:
        headers = {"_schema_name": tenant.schema_name}
        with tenant_context(tenant):
            ProductFactory(sku="mt-export-undo", stock=8)
            job = imports.request_import(
                staff,
                ContentFile(content),
                may_set_cost=False,
                language="en",
                publish_new=False,
                create_names=False,
                create_structure=False,
                replace_pictures=False,
                refetch_pictures=False,
            )
        check_catalogue_import.apply(args=[job.pk], headers=headers).get()
        with tenant_context(tenant):
            imports.start_applying(
                job.pk, staff, skip_errors=False, may_set_cost=False
            )
        apply_catalogue_import.apply(args=[job.pk], headers=headers).get()
        jobs.append(job)
    first, second = two_stores
    headers = {"_schema_name": first.schema_name}

    with tenant_context(first):
        undo = imports.request_undo(jobs[0].pk, staff, language="en")
    check_catalogue_import.apply(args=[undo.pk], headers=headers).get()
    with tenant_context(first):
        imports.start_applying(
            undo.pk, staff, skip_errors=False, may_set_cost=False
        )
    apply_catalogue_import.apply(args=[undo.pk], headers=headers).get()

    found = []
    for tenant in two_stores:
        with tenant_context(tenant):
            found.append(
                (
                    Product.objects.get(sku="mt-export-undo").stock,
                    CatalogueJob.objects.filter(kind="UNDO").count(),
                )
            )
    assert found == [(8, 1), (20, 0)]
    with tenant_context(second):
        assert CatalogueImport.objects.get(job=jobs[1]).can_be_undone


def test_the_pictures_of_two_stores(
    two_stores, staff, settings, tmp_path, monkeypatch
):
    """The same address in two stores: each fetches it and has its own file.
    One store fetches at a time, and the other's task comes back."""
    settings.MEDIA_ROOT = str(tmp_path / "media")
    sites = Sites()
    sites.there = {A: picture()}
    monkeypatch.setattr(fetching, "safe_fetch", sites)
    jobs = []
    for tenant in two_stores:
        headers = {"_schema_name": tenant.schema_name}
        with tenant_context(tenant):
            ProductFactory(sku="mt-export-cup", num_images=0)
            job = imports.request_import(
                staff,
                ContentFile(file_of(A, sku="mt-export-cup")),
                may_set_cost=False,
                language="en",
                publish_new=False,
                create_names=False,
                create_structure=False,
                replace_pictures=False,
                refetch_pictures=False,
            )
        check_catalogue_import.apply(args=[job.pk], headers=headers).get()
        with tenant_context(tenant):
            imports.start_applying(
                job.pk, staff, skip_errors=False, may_set_cost=False
            )
        # The rows; the pictures are the next run's.
        apply_catalogue_import.apply(args=[job.pk], headers=headers).get()
        jobs.append(job)

    def go_on(number: int) -> str:
        apply_catalogue_import.apply(
            args=[jobs[number].pk],
            headers={"_schema_name": two_stores[number].schema_name},
        ).get()
        with tenant_context(two_stores[number]):
            jobs[number].refresh_from_db()
        return jobs[number].status

    taken, done = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def another_store_fetches() -> None:
        with held_if_free(fetching.TURN):
            taken.set()
            assert done.wait(30)

    other = in_thread(another_store_fetches, failures)
    assert taken.wait(30), failures
    waited = [go_on(0), go_on(1)]
    done.set()
    other.finish(30)

    assert failures == []
    assert waited == [CatalogueJobStatus.APPLYING] * 2
    assert sites.asked == []

    while CatalogueJobStatus.APPLYING in (go_on(0), go_on(1)):
        pass

    assert sites.asked == [A, A]
    files = []
    for tenant in two_stores:
        with tenant_context(tenant):
            [image] = Product.objects.get(sku="mt-export-cup").images.all()
            assert (image.source_url, image.is_main) == (A, True)
            files.append(image.image.path)
    assert len(set(files)) == 2
    assert all(Path(file).is_file() for file in files)
