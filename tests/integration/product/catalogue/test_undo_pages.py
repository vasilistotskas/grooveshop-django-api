"""Undoing an import whose products and categories the pages of the store
show: what a page names stays, and is said."""

from __future__ import annotations

from unittest import mock

import pytest
import requests

from builder.factories import BuilderDocumentFactory, BuilderReferenceFactory
from builder.models import BuilderDocument
from builder.storefront import clear_catalogue_cache
from product.catalogue import imports
from product.models import CatalogueImport, Product, ProductCategory
from tests.integration.product.catalogue.test_import_apply import (
    product,
    states,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    rows_of,
    told,
    undo_of,
    undone,
    uploaded,
)
from tests.utils.builder import FakeCatalogue, document, hero
from vat.models import Vat


def stays(pages: str) -> list[tuple[str, str]]:
    text = (
        f"Pages of your store show it, so it stays as it is: {pages}. "
        "Take it off them first, then hide or delete it."
    )
    return [("", text)]


@pytest.fixture(autouse=True)
def storefront(settings):
    settings.NUXT_INTERNAL_BASE_URL = "http://storefront.test"
    fake = FakeCatalogue()
    clear_catalogue_cache()
    with mock.patch("builder.storefront.requests.get", side_effect=fake.get):
        yield fake
    clear_catalogue_cache()


@pytest.fixture
def this(owner) -> CatalogueImport:
    """An applied import of a shown cup, in a category of its own."""
    Vat.objects.get_or_create(value=24)
    content = csv_file(
        ["sku", "name_el", "price", "vat", "category"],
        ["cup", "Φλιτζάνι", 10, 24, "Κούπες"],
    )
    return apply_all(
        uploaded(owner, content, publish_new=True, create_structure=True),
        owner,
    )


def show(kind: str, pk: int, *, live: bool) -> str:
    """Put it on a page, released or a draft, and return what it is called."""
    if live:
        BuilderReferenceFactory(
            kind=kind, target=str(pk), document="page:offers"
        )
        return "Page: offers"
    BuilderDocumentFactory(
        key="page:offers",
        draft=document(("a", hero(link={"ref": {"kind": kind, "id": pk}}))),
    )
    return "Page: offers (not published)"


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("since", ["the import", "the preview"])
def test_a_product_on_a_page_is_neither_removed_nor_hidden(
    owner, this, live, since
):
    """Either would leave the page with an empty block."""
    cup = Product.objects.get(sku="cup")
    if since == "the preview":
        undo = undo_of(this, owner)
        assert undo.to_delete == 1
        page = show("product", cup.pk, live=live)
        undo = apply_all(undo, owner)
        assert (states(undo), undo.partly) == (["PARTLY"], 1)
    else:
        page = show("product", cup.pk, live=live)
        undo = undo_of(this, owner)
        assert (undo.to_delete, undo.to_update) == (0, 0)

    assert told(rows_of(undo)[0]) == stays(page)
    cup.refresh_from_db()
    assert (cup.active, cup.is_deleted) == (True, False)
    assert ProductCategory.objects.filter(pk=cup.category_id).exists()


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("since", ["the import", "the preview"])
def test_a_category_on_a_page_stays(owner, this, live, since):
    cups = ProductCategory.objects.get()
    undo = undo_of(this, owner) if since == "the preview" else None
    page = show("category", cups.pk, live=live)
    if undo is None:
        undo = undo_of(this, owner)
        assert undo.names.get().stays == f"It is in use: {page}."

    undo = apply_all(undo, owner)

    assert undo.names.get().stays == f"It is in use: {page}."
    assert ProductCategory.objects.filter(pk=cups.pk).exists()
    assert not Product.objects.filter(sku="cup").exists()


def test_the_preview_says_when_the_drafts_cannot_be_read(
    owner, this, storefront
):
    BuilderDocumentFactory(key="page:offers")
    storefront.failure = requests.ConnectionError("down")

    job = imports.request_undo(this.job_id, owner, language="en")
    imports.check(job.pk)

    undo = CatalogueImport.objects.select_related("job").get(job=job)
    assert (undo.job.status, undo.is_busy) == ("FAILED", False)
    assert undo.refusal == (
        "The pages of your store could not be checked just now. Try again in "
        "a few minutes."
    )
    storefront.failure = None
    assert undone(this, owner).deleted == 1


def test_apply_waits_for_drafts_that_cannot_be_read(owner, this, storefront):
    """Nothing goes meanwhile, and the import is not given up on."""
    undo = undo_of(this, owner)
    BuilderDocumentFactory(key="page:offers")
    storefront.failure = requests.ConnectionError("down")
    imports.start_applying(
        undo.job_id, owner, skip_errors=False, may_set_cost=False
    )

    with pytest.raises(ConnectionError):
        imports.apply_chunk(undo.job_id)

    undo.job.refresh_from_db()
    assert (undo.job.status, states(undo)) == ("APPLYING", ["WAITING"])
    storefront.failure = None
    while imports.apply_chunk(undo.job_id):
        pass
    assert not Product.objects.filter(sku="cup").exists()


def test_a_store_without_drafts_asks_the_storefront_nothing(
    owner, this, storefront
):
    assert not BuilderDocument.objects.exists()

    undone(this, owner)

    assert storefront.calls == []


@pytest.mark.parametrize("since", ["the import", "the preview"])
def test_a_product_the_import_turned_on_stays_on_a_page(owner, since):
    """The rest of the row goes back."""
    cup = product("cup", active=False)
    this = apply_all(
        uploaded(owner, csv_file(["sku", "active", "mpn"], ["cup", 1, "M"])),
        owner,
    )
    undo = undo_of(this, owner) if since == "the preview" else None
    page = show("product", cup.pk, live=True)
    if undo is None:
        undo = undo_of(this, owner)
        assert list(rows_of(undo)[0].changes) == ["mpn"]

    undo = apply_all(undo, owner)

    [(_column, text)] = stays(page)
    assert told(rows_of(undo)[0]) == [("active", text)]
    cup.refresh_from_db()
    assert (cup.active, cup.mpn) == (True, "")


def test_one_that_no_page_shows_is_turned_off_again(owner):
    cup = product("cup", active=False)
    this = apply_all(
        uploaded(owner, csv_file(["sku", "active"], ["cup", 1])), owner
    )

    undone(this, owner)

    cup.refresh_from_db()
    assert cup.active is False
