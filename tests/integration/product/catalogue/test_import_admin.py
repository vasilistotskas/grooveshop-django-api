"""The upload, the preview and its buttons, and who may use them (cases D)."""

from __future__ import annotations

import io
from decimal import Decimal
from unittest import mock

import pytest
from django.contrib.admin import site
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from openpyxl import load_workbook

from product.catalogue import imports, purging
from product.factories.product import ProductFactory
from product.models import Brand, CatalogueImport, CatalogueJob, Product
from product.tasks import apply_catalogue_import, check_catalogue_import
from tenant.enum import TenantMembershipRole
from tests.integration.product.catalogue.test_admin import (
    client_of,
    messages_of,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    requested,
    undo_of,
    undone,
    uploaded,
)
from tests.utils.page import read_page
from tests.utils.staff import store_staff
from vat.models import Vat


@pytest.fixture
def as_admin(tenant):
    return client_of(store_staff(tenant, role=TenantMembershipRole.ADMIN))


@pytest.fixture
def as_owner(owner):
    return client_of(owner)


@pytest.fixture
def as_staff(tenant):
    return client_of(store_staff(tenant, role=TenantMembershipRole.STAFF))


@pytest.fixture
def mug() -> Product:
    return ProductFactory(
        sku="mug", mpn="", stock=8, price=10, discount_percent=0, cost_price=4
    )


@pytest.fixture(autouse=True)
def queued():
    """The tasks queued; none runs."""
    with (
        mock.patch.object(check_catalogue_import, "apply_async") as check,
        mock.patch.object(apply_catalogue_import, "apply_async") as apply,
    ):
        yield {"check": check, "apply": apply}


def upload_page() -> str:
    return reverse("admin:product_product_import_file")


def page(this: CatalogueImport, name: str = "change") -> str:
    return reverse(f"admin:product_cataloguejob_{name}", args=[this.job_id])


def upload(client, content: bytes, name: str = "list.csv"):
    return client.post(
        upload_page(), {"file": SimpleUploadedFile(name, content)}
    )


def text(response) -> str:
    return " ".join(response.content.decode().split())


class TestTheUpload:
    def test_the_list_offers_it(self, as_admin, as_staff):
        products = reverse("admin:product_product_changelist")

        assert upload_page() in as_admin.get(products).content.decode()
        assert upload_page() not in as_staff.get(products).content.decode()

    def test_the_file_is_checked_and_its_page_opened(
        self, as_admin, mug, queued, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = upload(as_admin, csv_file(["sku", "mpn"], ["mug", "M"]))

        job = CatalogueJob.objects.get()
        assert response.url == page(job.catalogue_import)
        assert (job.kind, job.status, job.file_format) == (
            "IMPORT",
            "PENDING",
            "CSV",
        )
        assert queued["check"].call_args.kwargs["args"] == [job.pk]
        assert "No product changes." in text(as_admin.get(response.url))

    def test_a_file_that_is_too_large(self, as_admin, settings):
        settings.CATALOGUE_IMPORT_MAX_BYTES = 10

        response = upload(as_admin, b"sku;price\nmug;1\n")

        assert "The file is larger than 10" in text(response)
        assert CatalogueJob.objects.count() == 0

    def test_an_old_excel_file(self, as_admin):
        response = upload(as_admin, b"\xd0\xcf\x11\xe0" + b"\0" * 100)

        assert "This is an old Excel file (XLS)" in text(response)
        assert CatalogueJob.objects.count() == 0

    def test_while_another_is_at_work(self, as_admin, mug):
        upload(as_admin, csv_file(["sku", "mpn"], ["mug", "M"]))

        response = upload(as_admin, csv_file(["sku", "mpn"], ["mug", "N"]))

        assert "Another import is being checked or applied." in text(response)
        assert CatalogueJob.objects.count() == 1


class TestThePreview:
    def test_it_shows_each_change_and_says_nothing_changed_yet(
        self, as_admin, owner, mug
    ):
        content = csv_file(
            ["sku", "price", "active", "name_el"],
            ["mug", "9,5", "0", "<b>Νέα</b>"],
        )
        Product.objects.filter(pk=mug.pk).update(active=True)

        shown = text(as_admin.get(page(uploaded(owner, content))))

        assert (
            "Nothing has changed yet. The file would change 1 product." in shown
        )
        assert "<del>10.00</del> → <ins" in shown
        assert ">9.50</ins>" in shown
        assert "<del>Yes</del>" in shown
        # What a file says is never markup of the page.
        assert "&lt;b&gt;Νέα&lt;/b&gt;" in shown
        assert "<b>Νέα</b>" not in shown
        # It is hidden with the same row, so nobody is told of the price.
        assert "drops in price" not in shown
        assert "hx-trigger" not in shown.split('id="catalogue-import"')[1][:300]

    def test_it_says_how_many_can_send_an_alert(self, as_admin, owner, mug):
        Product.objects.filter(pk=mug.pk).update(active=True)

        shown = text(
            as_admin.get(
                page(uploaded(owner, csv_file(["sku", "price"], ["mug", 9])))
            )
        )

        assert "1 product drops in price" in shown

    def test_a_net_quantity_is_written_as_the_other_numbers(
        self, as_admin, owner, mug
    ):
        Product.objects.filter(pk=mug.pk).update(
            net_quantity=Decimal("1.488"), net_quantity_unit="m2"
        )
        content = csv_file(["sku", "net_quantity"], ["mug", "0,5"])

        # In Greek: a number left as it is stored has a point.
        response = as_admin.get(
            page(uploaded(owner, content)), headers={"accept-language": "el"}
        )

        assert "<del>1,488</del> → <ins" in text(response)
        assert ">0,5</ins>" in text(response)

    def test_a_long_text_is_shown_from_where_it_changes(
        self, as_admin, owner, mug
    ):
        long = "α" * 1000
        mug.set_current_language("el")
        mug.description = f"<p>{long} πριν {long}</p>"
        mug.save()
        content = csv_file(
            ["sku", "description_el"], ["mug", f"<p>{long} μετά {long}</p>"]
        )

        shown = text(as_admin.get(page(uploaded(owner, content))))

        assert "αα πριν αα" in shown
        assert "αα μετά αα" in shown
        assert long not in shown

    def test_the_errors_come_first_then_what_would_change(
        self, as_admin, owner, mug
    ):
        ProductFactory(sku="same", mpn="M")
        this = uploaded(
            owner,
            csv_file(
                ["sku", "mpn"], ["same", "M"], ["mug", "M"], ["nope", "M"]
            ),
        )

        def codes(query: str = "") -> list[str]:
            response = as_admin.get(f"{page(this)}{query}")
            return [row["row"].code for row in response.context["rows"]]

        assert codes() == ["nope", "mug", "same"]
        assert codes("?show=errors") == ["nope"]
        assert codes("?show=changes") == ["mug"]
        assert "Skip the 1 row with errors" in text(as_admin.get(page(this)))

    def test_on_a_phone_a_row_shows_its_problem_under_the_product(
        self, as_admin, owner, mug
    ):
        """A row is a card there: what the row does not have takes no line."""
        this = uploaded(
            owner, csv_file(["sku", "mpn"], ["mug", "M"], ["nope", "M"])
        )
        html = as_admin.get(page(this)).content.decode()
        (table,) = [
            each
            for each in read_page(html).all("table")
            if each.all(data_label="Problems")
        ]

        cards = {}
        for row in table.one("tbody").all("tr", class_="data-row"):
            title = row.one(data_card="title").words.split()[0]
            cards[title] = [
                cell.attrs["data-label"]
                for place in "123"
                for cell in row.all("td", data_card=place)
            ]
        assert cards == {"nope": ["Row", "Problems"], "mug": ["Row", "Changes"]}

    def test_the_page_costs_the_same_for_more_rows(self, as_admin, owner):
        def queries(count: int) -> int:
            for number in range(count):
                ProductFactory(sku=f"{count}-{number}", num_images=0)
            this = uploaded(
                owner,
                csv_file(
                    ["sku", "mpn"],
                    *([f"{count}-{n}", f"M{n}"] for n in range(count)),
                ),
            )
            with CaptureQueriesContext(connection) as captured:
                as_admin.get(page(this))
            return len(captured)

        queries(1)
        assert queries(2) == queries(7)

    def test_a_refused_file_says_why(self, as_admin, owner):
        this = uploaded(owner, csv_file(["sku", "stock_exported"], ["mug", 8]))

        assert "The file has no column that can be imported." in text(
            as_admin.get(page(this))
        )

    def test_a_price_is_shown_without_and_with_vat(self, as_admin, owner):
        vat, _created = Vat.objects.get_or_create(value=Decimal("24.0"))
        ProductFactory(sku="cup", price=10, discount_percent=0, vat=vat)
        this = uploaded(owner, csv_file(["sku", "price"], ["cup", 24]))

        [row] = as_admin.get(page(this)).context["rows"]

        assert row["changes"] == [
            {
                "heading": "Price without VAT",
                "before": "10.00",
                "after": "24.00",
                "is_new": False,
                "stock_today": None,
            },
            {
                "heading": "Price with VAT",
                "before": "12.40",
                "after": "29.76",
                "is_new": False,
                "stock_today": None,
            },
        ]

    def test_it_says_how_long_it_can_be_undone(self, as_admin, owner, mug):
        this = uploaded(owner, csv_file(["sku", "mpn"], ["mug", "M"]))

        shown = text(as_admin.get(page(this)))

        before_apply = shown.split(page(this, "apply"))[0]
        assert "For 7 days you can undo the import" in before_apply
        assert "An earlier price that was shown crossed out" in before_apply


class TestAStockWithoutTheOneAtTheExport:
    """The number of an old export goes over every sale since."""

    WARNING = (
        "The stock of 2 products will be set to the number in the file, "
        "whatever was sold since the file was made. With the column "
        "stock_exported, as in an exported file, a stock you leave as it was "
        "keeps those sales. One you change is still set to your number."
    )

    @pytest.fixture
    def three(self, mug) -> Product:
        for sku in ("cup", "jug"):
            ProductFactory(sku=sku, stock=8, num_images=0)
        return mug

    def file(self, owner, *lines) -> CatalogueImport:
        return uploaded(
            owner, csv_file(["sku", "stock", "stock_exported"], *lines)
        )

    def test_it_is_said_before_apply_with_the_stock_of_today(
        self, as_admin, owner, three
    ):
        this = self.file(
            owner, ["mug", 20, ""], ["cup", 20, ""], ["jug", 20, 8]
        )
        # Sold after the check.
        Product.objects.filter(pk=three.pk).update(stock=7)

        shown = text(as_admin.get(page(this)))

        before_apply = shown.split(page(this, "apply"))[0]
        assert self.WARNING in before_apply
        red = '<div class="text-red-700 dark:text-red-400">Stock today: '
        assert shown.count("Stock today:") == 3
        assert shown.count(f"{red}7</div>") == 1
        assert shown.count(f"{red}8</div>") == 1
        assert shown.count("<div>Stock today: 8</div>") == 1
        assert this.with_errors == 0

    def test_one_product(self, as_admin, owner, three):
        shown = text(as_admin.get(page(self.file(owner, ["mug", 20, ""]))))

        assert "The stock of 1 product will be set to the number" in shown

    def test_in_greek(self, owner, three):
        this = self.file(owner, ["mug", 20, ""], ["cup", 20, ""])

        with translation.override("el"):
            shown = text(client_of(owner).get(page(this)))

        assert (
            "Το απόθεμα 2 προϊόντων θα γίνει ο αριθμός του αρχείου, ό,τι κι "
            "αν πουλήθηκε από τότε που φτιάχτηκε το αρχείο. Με τη στήλη "
            "stock_exported, όπως σε ένα αρχείο εξαγωγής, όποιο απόθεμα "
            "αφήσετε όπως ήταν κρατά αυτές τις πωλήσεις. Όποιο αλλάξετε "
            "γίνεται και πάλι ο αριθμός που γράψατε."
        ) in shown
        assert "Απόθεμα σήμερα: 8" in shown

    def test_a_file_that_says_it_shows_the_stock_of_today_alone(
        self, as_admin, owner, three
    ):
        this = self.file(owner, ["mug", 20, 8], ["cup", 8, 8])

        shown = text(as_admin.get(page(this)))

        assert "whatever was sold" not in shown
        # Not of the one the file leaves as it was.
        assert shown.count("Stock today:") == 1

    @pytest.mark.parametrize(
        ("column", "cells"),
        [
            ("price", ("abc", "abc", 9)),
            # Known only once the whole file was read.
            ("external_reference", ("R-1", "R-1", "R-2")),
        ],
    )
    def test_not_for_a_row_with_an_error(
        self, as_admin, owner, three, column, cells
    ):
        this = uploaded(
            owner,
            csv_file(
                ["sku", "stock", column],
                ["mug", 20, cells[0]],
                ["cup", 20, cells[1]],
                # One to apply, or the page offers no Apply.
                ["jug", "", cells[2]],
            ),
        )

        shown = text(as_admin.get(page(this)))

        assert (this.with_errors, this.to_update) == (2, 1)
        assert page(this, "apply") in shown
        assert "whatever was sold" not in shown
        assert "Stock today:" not in shown

    def test_not_once_it_was_applied(self, as_admin, owner, three):
        this = apply_all(self.file(owner, ["mug", 20, ""]), owner)

        shown = text(as_admin.get(page(this)))

        assert "whatever was sold" not in shown
        assert "Stock today:" not in shown
        three.refresh_from_db()
        assert three.stock == 20

    def test_the_upload_page_says_they_go_together(self, as_admin):
        assert (
            "Keep the columns stock and stock_exported together, or leave out "
            "both. A stock you leave as it was keeps the sales since the "
            "export. One you change is set to your number, whatever was sold "
            "since."
        ) in text(as_admin.get(upload_page()))


class TestWhatIsOfferedOnceApplied:
    def names(self, client, this: CatalogueImport) -> set[str]:
        shown = text(client.get(page(this)))
        offered = {
            name
            for name in ("report", "before", "not_applied")
            if page(this, name) in shown
        }
        answered = {
            name
            for name in ("report", "before", "not_applied")
            if client.get(page(this, name)).status_code == 200
        }
        assert offered == answered
        return offered

    def test_nothing_before(self, as_admin, owner, mug):
        this = uploaded(owner, csv_file(["sku", "mpn"], ["mug", "M"]))

        assert self.names(as_admin, this) == set()

    def test_the_values_from_before(self, as_admin, owner, mug):
        this = uploaded(owner, csv_file(["sku", "mpn"], ["mug", "M"]))
        this = apply_all(this, owner)

        assert self.names(as_admin, this) == {"before"}
        response = as_admin.get(page(this, "before"))
        sheet = load_workbook(io.BytesIO(b"".join(response.streaming_content)))
        assert sheet["Products"]["C2"].value == "#CLEAR"

    def test_nothing_after_the_day_it_says(self, as_admin, owner, mug):
        """The purge is at night, and can fail."""
        this = uploaded(
            owner,
            csv_file(
                ["sku", "mpn", "stock"], ["mug", "M", 9], ["nope", "M", 1]
            ),
        )
        Product.objects.filter(pk=mug.pk).update(mpn="by hand")
        this = apply_all(this, owner, skip_errors=True)
        assert self.names(as_admin, this) == {"report", "before", "not_applied"}

        CatalogueJob.objects.filter(pk=this.job_id).update(
            expires_at=timezone.now()
        )
        assert self.names(as_admin, this) == set()

        assert purging.purge() == {"purged": 1, "stranded": 0}
        assert self.names(as_admin, this) == set()

    def test_no_values_from_before_when_nothing_was_written(
        self, as_admin, owner, mug
    ):
        this = uploaded(owner, csv_file(["sku", "mpn"], ["mug", "M"]))
        Product.objects.filter(pk=mug.pk).update(mpn="by hand")
        this = apply_all(this, owner)

        assert (this.partly, self.names(as_admin, this)) == (1, {"not_applied"})

    def test_what_was_not_applied(self, as_admin, owner, mug):
        this = uploaded(
            owner, csv_file(["sku", "mpn"], ["mug", "M"], ["nope", "M"])
        )
        imports.start_applying(
            this.job_id, owner, skip_errors=True, may_set_cost=False
        )
        assert self.names(as_admin, this) == {"report"}
        imports.stop(this.job_id)

        assert self.names(as_admin, this) == {"report", "not_applied"}
        assert "1 product was not created or changed, or not in full." in text(
            as_admin.get(page(this))
        )


class TestTheButtons:
    @pytest.fixture
    def this(self, owner, mug) -> CatalogueImport:
        return uploaded(
            owner, csv_file(["sku", "mpn"], ["mug", "M"], ["nope", "M"])
        )

    def status(self, this: CatalogueImport) -> str:
        return CatalogueJob.objects.get(pk=this.job_id).status

    def test_apply(
        self, as_admin, this, queued, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = as_admin.post(page(this, "apply"), {"skip_errors": "on"})

        assert response.url == page(this)
        assert self.status(this) == "APPLYING"
        assert queued["apply"].call_args.kwargs["args"] == [this.job_id]
        applying = text(as_admin.get(page(this)))
        assert "0 of 1 products" in applying
        assert page(this, "stop") in applying

    def test_errors_are_not_skipped_by_leaving_the_box_out(
        self, as_admin, this, queued
    ):
        response = as_admin.post(page(this, "apply"), follow=True)

        assert messages_of(response) == [
            "Some rows have errors. Correct them, or choose to skip them."
        ]
        assert self.status(this) == "REVIEW"
        queued["apply"].assert_not_called()

    def test_looking_at_an_address_applies_nothing(self, as_admin, this):
        assert as_admin.get(page(this, "apply")).status_code == 405
        assert as_admin.get(page(this, "stop")).status_code == 405
        assert self.status(this) == "REVIEW"

    def test_stop(self, as_admin, this):
        as_admin.post(page(this, "apply"), {"skip_errors": "on"})

        as_admin.post(page(this, "stop"))

        assert self.status(this) == "STOPPED"

    def test_the_report_is_the_rows_with_what_is_wrong(self, as_admin, this):
        response = as_admin.get(page(this, "report"))

        content = io.BytesIO(b"".join(response.streaming_content))
        sheet = load_workbook(content)["Products"]
        assert [list(row) for row in sheet.iter_rows(values_only=True)] == [
            ["problem", "sku", "mpn"],
            [
                (
                    "sku: No product has this code. To create one, fill in "
                    "its name_el, price, vat too."
                ),
                "nope",
                "M",
            ],
        ]

    def test_the_corrected_report_can_be_uploaded(self, owner, this):
        workbook = load_workbook(this.report.open("rb"))
        workbook["Products"]["B2"] = "cup"
        content = io.BytesIO()
        workbook.save(content)
        ProductFactory(sku="cup", mpn="")

        again = uploaded(owner, content.getvalue())

        assert (again.rows_total, again.to_update) == (1, 1)
        assert again.notices == []


class TestWhoMay:
    def test_the_release_that_brings_the_permission_passes_its_checks(self):
        """They run before the migration that creates it."""
        Permission.objects.filter(codename="import_catalogue").delete()

        assert site.get_model_admin(Product).check() == []

    @pytest.fixture
    def this(self, owner, mug) -> CatalogueImport:
        return uploaded(owner, csv_file(["sku", "mpn"], ["mug", "M"]))

    def test_staff_may_not(self, as_staff, this):
        assert [
            as_staff.get(upload_page()).status_code,
            upload(as_staff, b"sku;mpn\nmug;M\n").status_code,
            as_staff.get(page(this)).status_code,
            as_staff.get(page(this, "report")).status_code,
            as_staff.get(page(this, "before")).status_code,
            as_staff.get(page(this, "not_applied")).status_code,
            as_staff.post(page(this, "apply")).status_code,
            as_staff.post(page(this, "stop")).status_code,
        ] == [403] * 8
        assert CatalogueJob.objects.get().status == "REVIEW"

    def test_an_import_that_is_not_there(self, as_admin):
        for name in ("report", "before", "not_applied", "apply", "stop"):
            url = reverse(f"admin:product_cataloguejob_{name}", args=[999])
            posts = name in ("apply", "stop")
            method = as_admin.post if posts else as_admin.get
            assert method(url).status_code == 404

    def test_the_owners_cost_prices_are_nowhere_for_an_admin(
        self, as_admin, as_owner, owner, mug
    ):
        this = uploaded(
            owner,
            csv_file(
                ["sku", "cost_price", "mpn"],
                ["mug", "3,3333", "M"],
                ["nope", 1, "M"],
            ),
            may_set_cost=True,
        )

        shown = text(as_admin.get(page(this)))

        for value in ("3.33", "4.00"):
            assert value not in shown
            assert value in text(as_owner.get(page(this)))
        assert "Only an owner sees the cost price." in shown
        assert "only an owner can apply it" in shown
        assert page(this, "apply") not in shown
        assert as_admin.get(page(this, "report")).status_code == 403
        assert as_owner.get(page(this, "report")).status_code == 200
        response = as_admin.post(page(this, "apply"), follow=True)
        assert messages_of(response) == [
            "This import changes cost prices, so only an owner can apply it."
        ]
        assert CatalogueJob.objects.get(pk=this.job_id).status == "REVIEW"

        apply_all(this, owner, skip_errors=True)

        def files(content: str) -> list[str]:
            """The downloads the page links to."""
            return [
                name
                for name in ("report", "before", "not_applied")
                if f'href="{page(this, name)}"' in content
            ]

        assert files(as_admin.get(page(this)).content.decode()) == []
        assert files(as_owner.get(page(this)).content.decode()) == [
            "report",
            "before",
        ]
        assert as_admin.get(page(this, "before")).status_code == 403
        assert as_admin.get(page(this, "not_applied")).status_code == 403

    def test_an_admins_own_file_leaves_the_cost_prices_out_of_the_report(
        self, as_admin, mug, tenant
    ):
        this = uploaded(
            store_staff(tenant, role=TenantMembershipRole.ADMIN),
            csv_file(["sku", "cost_price", "mpn"], ["nope", "3,33", "M"]),
        )

        response = as_admin.get(page(this, "report"))

        content = io.BytesIO(b"".join(response.streaming_content))
        sheet = load_workbook(content)["Products"]
        assert [cell.value for cell in sheet[1]] == ["problem", "sku", "mpn"]


def test_a_file_that_is_not_read_yet_waits_for_its_turn(as_owner, owner, mug):
    job = requested(owner, csv_file(["sku", "mpn"], ["mug", "M"]))

    content = as_owner.get(
        page(CatalogueImport.objects.get(job=job))
    ).content.decode()

    assert "The file waits for its turn: one file is checked at a" in content
    assert "The file is being read" not in content
    assert 'hx-trigger="every 3s"' in content


class TestUndo:
    @pytest.fixture
    def applied(self, owner, mug) -> CatalogueImport:
        return apply_all(
            uploaded(owner, csv_file(["sku", "price"], ["mug", 5])), owner
        )

    def test_the_button_works_out_the_undo_and_shows_it(
        self, as_admin, applied, queued, django_capture_on_commit_callbacks
    ):
        assert (
            "See what an undo would change"
            in as_admin.get(page(applied)).content.decode()
        )

        with django_capture_on_commit_callbacks(execute=True):
            response = as_admin.post(page(applied, "undo"))

        undo = CatalogueImport.objects.get(undoes=applied)
        assert response["Location"] == page(undo)
        assert queued["check"].call_args.kwargs["args"] == [undo.job_id]
        content = as_admin.get(page(undo)).content.decode()
        assert "What the undo would change is being worked out" in content
        assert "What was here" not in content

    def test_nothing_changes_before_who_sees_it_agrees(
        self, as_admin, owner, mug, applied
    ):
        undo = undo_of(applied, owner)

        content = as_admin.get(page(undo)).content.decode()

        assert "The undo would change 1 product." in content
        assert "<del>5.00</del>" in content
        assert "Prices go back from now on." in content
        assert "Customers get no message" in content
        assert page(undo, "apply") in content
        assert page(applied) in content
        mug.refresh_from_db()
        assert mug.price.amount == 5
        as_admin.post(page(undo, "apply"))
        undo.job.refresh_from_db()
        assert undo.job.status == "APPLYING"

    def test_one_that_is_done_is_offered_no_more(
        self, as_admin, owner, applied
    ):
        undo = undone(applied, owner)

        content = as_admin.get(page(applied)).content.decode()
        assert "See what an undo would change" not in content
        assert page(undo) in content
        assert (
            "1 product was changed."
            in as_admin.get(page(undo)).content.decode()
        )
        assert as_admin.get(page(undo, "before")).status_code == 404
        response = as_admin.post(page(applied, "undo"), follow=True)
        assert messages_of(response) == ["This import can no longer be undone."]

    def test_staff_who_cannot_import_cannot_undo(
        self, as_staff, owner, applied
    ):
        assert as_staff.post(page(applied, "undo")).status_code == 403
        assert as_staff.get(page(undo_of(applied, owner))).status_code == 403

    def test_a_get_undoes_nothing(self, as_admin, applied):
        assert as_admin.get(page(applied, "undo")).status_code == 405
        assert CatalogueImport.objects.count() == 1

    def test_cost_prices_are_an_owners(self, as_admin, as_owner, owner, mug):
        this = apply_all(
            uploaded(
                owner,
                csv_file(["sku", "cost_price"], ["mug", "3.21"]),
                may_set_cost=True,
            ),
            owner,
        )
        undo = undo_of(this, owner)

        content = as_admin.get(page(undo)).content.decode()
        assert "3.21" not in content
        assert "so only an owner can undo it" in content
        assert page(undo, "apply") not in content
        as_admin.post(page(undo, "apply"))
        undo.job.refresh_from_db()
        assert undo.job.status == "REVIEW"

        content = as_owner.get(page(undo)).content.decode()
        assert "3.21" in content
        assert page(undo, "apply") in content

    def test_the_names_that_go_and_those_that_stay(self, as_admin, owner, mug):
        this = apply_all(
            uploaded(
                owner,
                csv_file(["sku", "brand", "tags"], ["mug", "Acme", "Sale"]),
            ),
            owner,
        )
        ProductFactory(brand=Brand.objects.get(name="Acme"), num_tags=0)

        content = " ".join(
            as_admin.get(page(undo_of(this, owner))).content.decode().split()
        )

        assert "Stays. It is in use: Products." in content
        assert content.count("Is removed") == 1

    def test_a_name_that_failed_can_be_tried_again(self, as_admin, owner, mug):
        this = apply_all(
            uploaded(owner, csv_file(["sku", "brand"], ["mug", "Acme"])),
            owner,
        )
        with mock.patch.object(Brand, "delete", side_effect=ValueError):
            undo = undone(this, owner)
        assert undo.failed == 0

        content = " ".join(as_admin.get(page(undo)).content.decode().split())

        assert "For those that failed, start a new undo" in content
        assert "Left as it was" not in content
        assert this.can_be_undone

    def test_the_list_shows_it(self, as_admin, owner, applied):
        undo = undone(applied, owner)

        content = as_admin.get(
            reverse("admin:product_cataloguejob_changelist")
        ).content.decode()

        assert f"Undo of an import #{undo.job_id}" in content
