"""The page that asks what another shop's file does not say."""

from __future__ import annotations

import re
from unittest import mock

import pytest

from product.catalogue import imports
from product.models import CatalogueImport, CatalogueJob
from product.tasks import check_catalogue_import
from tenant.enum import TenantMembershipRole
from tests.integration.product.catalogue.shops import (
    answered,
    asked,
    of_woocommerce,
    rates,
)
from tests.integration.product.catalogue.test_admin import (
    client_of,
    messages_of,
)
from tests.integration.product.catalogue.test_import_admin import page, text
from tests.integration.product.catalogue.uploads import csv_file, uploaded
from tests.utils.staff import store_staff
from vat.models import Vat

GIVEN = {
    "prices_with_vat": "0",
    "vat_0": "24.0",
    "vat_1": "13.0",
    "vat_2": "0.0",
    "language": "el",
    "brand_attribute": "attribute:Μάρκα",
    "create_structure": "on",
}


@pytest.fixture
def as_admin(tenant):
    return client_of(store_staff(tenant, role=TenantMembershipRole.ADMIN))


@pytest.fixture(autouse=True)
def queued():
    with mock.patch.object(check_catalogue_import, "apply_async") as check:
        yield check


@pytest.fixture
def this(owner) -> CatalogueImport:
    rates()
    return asked(
        owner,
        of_woocommerce(
            {"Tax class": "", "Attribute 1 name": "Μάρκα"}
            | {"Attribute 1 value(s)": "Bosch"},
            {"Tax class": "%ce%b2%ce%b9%ce%b2%ce%bb%ce%af%ce%b1"},
            {"Tax status": "none"},
        ),
    )


def status(this: CatalogueImport) -> str:
    return CatalogueJob.objects.get(pk=this.job_id).status


def test_it_asks_with_nothing_chosen(as_admin, this):
    shown = text(as_admin.get(page(this)))

    assert "Waiting for your answers" in shown
    assert "This is a product export of WooCommerce." in shown
    assert "VAT of the standard tax class" in shown
    # As the shop calls it, and not as an address has it.
    assert "VAT of the tax class &quot;βιβλία&quot;" in shown
    assert "VAT of the products without tax" in shown
    assert "A new product needs a name in Greek." in shown
    assert '<option value="24.0">24%</option>' in shown
    fields = re.findall(r'<select name="(\w+)".*?</select>', shown)
    assert sorted(fields) == [
        "brand_attribute",
        "language",
        "prices_with_vat",
        "vat_0",
        "vat_1",
        "vat_2",
    ]
    for each in re.finditer(r'<select name="\w+".*?</select>', shown):
        # The first, which a browser shows, is no answer.
        [first, *others] = re.findall(r"<option[^>]*>[^<]*", each[0])
        assert first == '<option value="" selected>Choose'
        assert not any("selected" in other for other in others)
    assert page(this, "apply") not in shown


def test_the_answers_let_the_check_go_on(
    as_admin, this, queued, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = as_admin.post(page(this, "answer"), GIVEN)

    assert response.url == page(this)
    assert queued.call_args.kwargs["args"] == [this.job_id]
    this.refresh_from_db()
    assert this.answers == {
        "prices_with_vat": False,
        "vat": {
            "class:": "24.0",
            "class:βιβλία": "13.0",
            "untaxed": "0.0",
        },
        "language": "el",
        "brand_attribute": "Μάρκα",
    }
    assert (status(this), this.is_busy, this.create_structure) == (
        "PENDING",
        True,
        True,
    )
    assert imports.check(this.job_id) is True
    assert "New products" in text(as_admin.get(page(this)))


@pytest.mark.parametrize(
    "left_out",
    [
        "prices_with_vat",
        "vat_0",
        "vat_1",
        "vat_2",
        "language",
        "brand_attribute",
    ],
)
def test_each_has_to_be_answered(as_admin, this, queued, left_out):
    response = as_admin.post(page(this, "answer"), GIVEN | {left_out: ""})

    assert response.status_code == 200
    assert "This field is required." in text(response)
    assert status(this) == "ASKING"
    queued.assert_not_called()


def test_no_attribute_is_the_brand(as_admin, this):
    as_admin.post(page(this, "answer"), GIVEN | {"brand_attribute": "none"})

    this.refresh_from_db()
    assert this.answers["brand_attribute"] == ""


@pytest.mark.parametrize("chosen", [True, False])
def test_what_may_be_created_starts_as_it_was_at_the_upload(
    as_admin, owner, chosen
):
    rates()
    this = asked(owner, of_woocommerce({}), create_structure=chosen)

    shown = text(as_admin.get(page(this)))

    [switch] = re.findall(r'<input[^>]*name="create_structure"[^>]*>', shown)
    attributes = re.sub(r'\w+="[^"]*"', "", switch)
    assert ("checked" in attributes) is chosen


def test_a_rate_the_store_does_not_have(as_admin, this, queued):
    response = as_admin.post(page(this, "answer"), GIVEN | {"vat_0": "19.0"})

    assert "Select a valid choice" in text(response)
    assert status(this) == "ASKING"


def test_no_question_of_a_brand_when_the_file_has_them(as_admin, owner):
    rates()
    this = asked(owner, of_woocommerce({"Brands": "Bosch"}))

    assert "The attribute that is the brand" not in text(
        as_admin.get(page(this))
    )


def test_a_store_without_rates_is_told(as_admin, owner):
    Vat.objects.all().delete()
    this = asked(owner, of_woocommerce({}))

    assert "Your store has no VAT rates." in text(as_admin.get(page(this)))


def test_answered_before(as_admin, this, queued):
    imports.answer(
        this.job_id,
        {"prices_with_vat": True, "vat": {}, "language": "el"},
        create_structure=False,
    )

    response = as_admin.post(page(this, "answer"), GIVEN, follow=True)

    assert messages_of(response) == ["This import does not wait for answers."]
    this.refresh_from_db()
    assert this.answers["vat"] == {}


def test_what_is_not_imported_has_a_tab(as_admin, owner):
    rates()
    this = answered(
        owner, of_woocommerce({"SKU": "set", "Type": "grouped"}, {"SKU": "ok"})
    )

    shown = text(as_admin.get(page(this) + "?show=left_out"))

    assert "It only groups other products" in shown
    assert ">set<" in shown
    assert ">ok<" not in shown
    assert "skip_errors" not in shown
    assert ">set<" not in text(as_admin.get(page(this) + "?show=warnings"))


def test_who_may(tenant, as_admin, this, owner):
    staff = client_of(store_staff(tenant, role=TenantMembershipRole.STAFF))
    ours = uploaded(owner, csv_file(["sku", "mpn"], ["mug", "M"]))

    assert staff.post(page(this, "answer"), GIVEN).status_code == 403
    assert as_admin.get(page(this, "answer")).status_code == 405
    assert as_admin.post(page(ours, "answer"), GIVEN).status_code == 404
    assert status(this) == "ASKING"


def test_shopify_questions_page_and_answers(
    as_admin, owner, queued, django_capture_on_commit_callbacks
):
    rates()
    content = csv_file(
        ["URL handle", "Title", "Vendor", "Price", "Charge tax"],
        ["mug", "Mug", "ClayWorks", "12.00", "true"],
        ["book", "Book", "StudioPress", "15.00", "false"],
        separator=",",
    )
    this = asked(owner, content)

    shown = text(as_admin.get(page(this)))

    assert "This is a product export of Shopify." in shown
    assert "In Shopify: Settings, Taxes and duties" in shown
    assert "VAT of the taxed products" in shown
    assert "VAT of the products without tax" in shown
    assert "The attribute that is the brand" not in shown

    with django_capture_on_commit_callbacks(execute=True):
        response = as_admin.post(
            page(this, "answer"),
            {
                "prices_with_vat": "1",
                "vat_0": "24.0",
                "vat_1": "0.0",
                "language": "el",
            },
        )

    assert response.url == page(this)
    this.refresh_from_db()
    assert this.answers == {
        "prices_with_vat": True,
        "vat": {"taxed": "24.0", "untaxed": "0.0"},
        "language": "el",
        "brand_attribute": "",
    }
    assert imports.check(this.job_id) is True
    assert "New products" in text(as_admin.get(page(this)))
