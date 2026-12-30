"""Who exports, who sees the files and who downloads them."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock
from uuid import uuid4

import pytest
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.db.models.fields.files import FieldFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from product.catalogue import jobs
from product.factories.product import ProductFactory
from product.models import CatalogueJob
from product.tasks import export_catalogue
from tenant.enum import TenantMembershipRole
from tests.integration.product.catalogue.files import cells_of, export
from tests.utils.staff import store_staff

LIST = "admin:product_product_changelist"


def client_of(user) -> Client:
    client = Client()
    client.force_login(
        user, backend="tenant.auth_backends.PlatformStaffBackend"
    )
    return client


@pytest.fixture
def as_owner(owner) -> Client:
    return client_of(owner)


@pytest.fixture
def as_staff(tenant) -> Client:
    return client_of(store_staff(tenant, role=TenantMembershipRole.STAFF))


@pytest.fixture(autouse=True)
def queued():
    """The tasks queued, none of them run."""
    with mock.patch.object(export_catalogue, "apply_async") as apply_async:
        yield apply_async


def job_page(job: CatalogueJob) -> str:
    return reverse("admin:product_cataloguejob_change", args=[job.pk])


def download(job: CatalogueJob) -> str:
    return reverse("admin:product_cataloguejob_download", args=[job.uuid])


def messages_of(response) -> list[str]:
    return [str(message) for message in response.context["messages"]]


class TestTheSelectedProducts:
    def ask(self, client, products, **data):
        return client.post(
            f"{reverse(LIST)}?q=q7x",
            {
                "action": "export_selected",
                ACTION_CHECKBOX_NAME: [product.pk for product in products],
                **data,
            },
        )

    def test_the_format_is_asked_first(self, as_staff):
        products = [ProductFactory(sku=f"q7x-{number}") for number in range(2)]

        response = self.ask(as_staff, products)

        content = response.content.decode()
        assert response.status_code == 200
        assert "2 products selected." in content
        assert f'action="{reverse(LIST)}?q=q7x"' in content
        assert "with_cost_price" not in content
        assert CatalogueJob.objects.count() == 0

    def test_the_job_is_made_and_its_page_opened(
        self, as_staff, queued, django_capture_on_commit_callbacks
    ):
        chosen, _other = (ProductFactory(sku=f"q7x-{n}") for n in range(2))

        with django_capture_on_commit_callbacks(execute=True):
            response = self.ask(
                as_staff, [chosen], _form_submitted="True", file_format="CSV"
            )

        job = CatalogueJob.objects.get()
        assert response.url == job_page(job)
        assert (job.product_ids, job.file_format, job.language) == (
            [chosen.pk],
            "CSV",
            "en",
        )
        assert job.with_cost_price is False
        assert queued.call_args.kwargs["args"] == [job.pk]

    def test_all_of_the_search_can_be_selected(self, as_staff):
        lamps = [ProductFactory(sku=f"q7x-{number}") for number in range(3)]
        ProductFactory(sku="mug")

        page = self.ask(as_staff, lamps[:1], select_across="1")
        self.ask(
            as_staff,
            lamps[:1],
            select_across="1",
            _form_submitted="True",
            file_format="XLSX",
        )

        assert "3 products selected." in page.content.decode()
        assert 'name="select_across" value="1"' in page.content.decode()
        assert CatalogueJob.objects.get().product_ids == [
            lamp.pk for lamp in lamps
        ]


class TestTheList:
    @property
    def url(self) -> str:
        return reverse("admin:product_product_export_list")

    def ask(self, client, opened_on: str, **data):
        return client.post(
            self.url,
            {"_form_submitted": "True", "file_format": "XLSX", **data},
            headers={"HX-Request": "true", "HX-Current-URL": opened_on},
        )

    def test_what_its_filters_show_is_exported(self, as_staff):
        lamps = [
            ProductFactory(sku=f"q7x-{number}", active=number != 1)
            for number in range(3)
        ]
        ProductFactory(sku="mug", active=True)

        response = self.ask(
            as_staff,
            "https://api.example.com/admin/product/product/"
            "?q=q7x&active__exact=1&p=2",
        )

        job = CatalogueJob.objects.get()
        assert job.product_ids == [lamps[0].pk, lamps[2].pk]
        assert response.headers["HX-Redirect"] == job_page(job)

    def test_an_empty_list_is_refused(self, as_staff):
        response = self.ask(
            as_staff, "https://elsewhere.example/any/page/?q=nothing"
        )

        assert response.headers["HX-Redirect"] == f"{reverse(LIST)}?q=nothing"
        assert messages_of(as_staff.get(reverse(LIST))) == [
            "There are no products to export."
        ]
        assert CatalogueJob.objects.count() == 0

    def test_a_list_nobody_named_is_not_guessed(self, as_staff):
        ProductFactory()

        response = as_staff.post(
            self.url, {"_form_submitted": "True", "file_format": "XLSX"}
        )

        assert response.status_code == 400
        assert CatalogueJob.objects.count() == 0

    @pytest.mark.parametrize(
        ("role", "offered"),
        [
            (TenantMembershipRole.OWNER, True),
            (TenantMembershipRole.ADMIN, False),
            (TenantMembershipRole.STAFF, False),
        ],
    )
    def test_only_the_owner_adds_the_cost_price(self, tenant, role, offered):
        ProductFactory()
        client = client_of(store_staff(tenant, role=role))
        opened_on = f"https://api.example.com{reverse(LIST)}"

        dialog = client.get(self.url).content.decode()
        self.ask(client, opened_on, with_cost_price="on")

        assert ("with_cost_price" in dialog) is offered
        assert CatalogueJob.objects.get().with_cost_price is offered


class TestTheJobsPage:
    def test_a_running_job_asks_for_itself_again(self, as_staff, owner):
        job = CatalogueJob.objects.create(
            kind="EXPORT",
            status="RUNNING",
            file_format="XLSX",
            language="en",
            with_cost_price=False,
            product_ids=[1, 2, 3, 4],
            done=1,
            requested_by=owner,
        )

        content = as_staff.get(job_page(job)).content.decode()

        assert "1 of 4 products" in content
        assert 'hx-trigger="every 3s"' in content
        assert download(job) not in content

    def test_a_ready_file_is_offered(self, as_staff, owner):
        job = export(owner, [ProductFactory()])

        content = as_staff.get(job_page(job)).content.decode()

        until = date_format(
            timezone.localtime(job.expires_at), "SHORT_DATE_FORMAT"
        )
        assert 'hx-trigger="every' not in content
        assert f"1 product. You can download the file until {until}." in content
        assert download(job) in content

    def test_a_file_with_the_cost_prices_is_offered_to_the_owner_alone(
        self, as_owner, as_staff, owner
    ):
        job = export(owner, [ProductFactory()], with_cost_price=True)

        assert download(job) in as_owner.get(job_page(job)).content.decode()
        content = as_staff.get(job_page(job)).content.decode()
        assert download(job) not in content
        assert "only an owner can download it" in content

    def test_the_list_of_files_names_who_asked(self, as_staff, owner):
        export(owner, [ProductFactory()])

        response = as_staff.get(
            reverse("admin:product_cataloguejob_changelist")
        )

        assert owner.get_full_name() in response.content.decode()


class TestTheDownload:
    def test_the_file(self, as_staff, owner):
        job = export(owner, [ProductFactory(sku="A-1")])

        response = as_staff.get(download(job))

        with job.file.open("rb") as file:
            assert b"".join(response.streaming_content) == file.read()
        made_on = timezone.localdate(job.created_at).isoformat()
        assert response.headers["Content-Disposition"] == (
            f'attachment; filename="catalogue-{made_on}.xlsx"'
        )
        assert "no-store" in response.headers["Cache-Control"]
        assert [row["sku"] for row in cells_of(job)] == ["A-1"]

    @pytest.mark.parametrize(
        ("role", "status"),
        [
            (TenantMembershipRole.OWNER, 200),
            (TenantMembershipRole.ADMIN, 403),
            (TenantMembershipRole.STAFF, 403),
        ],
    )
    def test_cost_prices_are_the_owners(self, tenant, owner, role, status):
        job = export(owner, [ProductFactory()], with_cost_price=True)

        response = client_of(store_staff(tenant, role=role)).get(download(job))

        assert response.status_code == status

    def test_a_file_past_its_week_is_not_served_before_the_sweep(
        self, as_staff, owner
    ):
        job = export(owner, [ProductFactory()])
        CatalogueJob.objects.filter(pk=job.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        response = as_staff.get(download(job), follow=True)

        assert response.redirect_chain == [(job_page(job), 302)]
        assert messages_of(response) == [
            "This file can no longer be downloaded."
        ]

    def test_a_file_the_sweep_deletes_while_it_is_asked_for(
        self, as_staff, owner
    ):
        job = export(owner, [ProductFactory()])
        job.refresh_from_db()
        clock = [timezone.now()]
        opened = FieldFile.open

        def swept_first(file, mode="rb"):
            clock[0] = job.expires_at + timedelta(seconds=1)
            assert jobs.sweep()["expired"] == 1
            return opened(file, mode)

        with (
            mock.patch("django.utils.timezone.now", lambda: clock[0]),
            mock.patch.object(FieldFile, "open", swept_first),
        ):
            response = as_staff.get(download(job))
            page = as_staff.get(response.url)

        assert (response.status_code, response.url) == (302, job_page(job))
        assert messages_of(page) == ["This file can no longer be downloaded."]

    def test_a_file_missing_within_its_week_is_a_fault(self, as_staff, owner):
        job = export(owner, [ProductFactory()])
        job.file.storage.delete(job.file.name)

        with pytest.raises(FileNotFoundError):
            as_staff.get(download(job))

    def test_a_job_that_is_not_there(self, as_staff):
        url = reverse("admin:product_cataloguejob_download", args=[uuid4()])

        assert as_staff.get(url).status_code == 404

    def test_a_visitor_is_sent_to_sign_in(self, owner):
        job = export(owner, [ProductFactory()])

        response = Client().get(download(job))

        assert response.status_code == 302
        assert response["Location"].startswith(reverse("admin:login"))

    def test_who_may_not_see_products_may_not_see_their_files(
        self, as_staff, owner
    ):
        job = export(owner, [ProductFactory()])

        with mock.patch(
            "user.models.account.UserAccount.has_perm",
            lambda self, perm, obj=None: (
                perm not in ("product.view_product", "product.change_product")
            ),
        ):
            statuses = [
                as_staff.get(url).status_code
                for url in (
                    download(job),
                    job_page(job),
                    TestTheList().url,
                )
            ]

        assert statuses == [403, 403, 403]
