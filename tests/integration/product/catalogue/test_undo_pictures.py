"""Undoing an import that brought pictures (cases P17 to P19 of
django#1252)."""

from __future__ import annotations

from unittest import mock

import pytest
from django.core.files.storage import default_storage

from product.catalogue import fetching, imports
from product.catalogue.imports import NotNow
from product.models import Product, ProductImage
from tests.integration.product.catalogue.sites import (
    A,
    B,
    file_of,
    image,
    of,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    rows_of,
    undo_of,
    undone,
    uploaded,
)
from vat.models import Vat

pytestmark = pytest.mark.usefixtures("media")


def with_text(this: ProductImage, text: str) -> ProductImage:
    this.set_current_language("el")
    this.alt_text = text
    this.save()
    return this


def texts(of_product: Product) -> list[str]:
    return [
        text.alt_text
        for each in of_product.images.order_by("-is_main", "sort_order")
        for text in each.translations.all()
    ]


def test_what_it_added_goes_and_the_main_one_is_as_before(owner, cup, sites):
    old = image(cup, is_main=True)
    this = apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)
    assert of(cup)[0] == (A, True)

    undo = undo_of(this, owner)
    [row] = rows_of(undo)
    now, after = row.changes["images"]
    assert (row.action, now.count("|"), after) == ("UPDATE", 2, old.image.url)
    assert len(of(cup)) == 3
    apply_all(undo, owner)

    assert of(cup) == [(old.image.name, True)]


def test_what_it_replaced_comes_back(owner, cup, sites):
    """With its place, its text and where it was from."""
    first = with_text(image(cup, is_main=True, source_url=B), "πρώτη")
    second = with_text(image(cup, "white"), "δεύτερη")
    before = of(cup)
    this = apply_all(uploaded(owner, file_of(A), replace_pictures=True), owner)
    assert of(cup) == [(A, True)]

    undone(this, owner)

    assert of(cup) == before
    assert texts(cup) == ["πρώτη", "δεύτερη"]
    assert set(cup.images.values_list("image", flat=True)) == {
        first.image.name,
        second.image.name,
    }


def test_a_text_goes_back(owner, cup, sites):
    old = with_text(image(cup, is_main=True), "παλιό")
    this = apply_all(
        uploaded(owner, file_of(old.image.url, image_alt_el="νέο")), owner
    )
    assert texts(cup) == ["νέο"]

    undone(this, owner)

    assert texts(cup) == ["παλιό"]


def test_a_picture_that_someone_edited_stays(owner, cup, sites):
    this = apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)
    with_text(cup.images.get(source_url=B), "με το χέρι")

    undone(this, owner)

    assert of(cup) == [(B, True)]


def test_nothing_goes_while_the_file_of_one_it_replaced_is_away(
    owner, cup, sites
):
    """The volume may be, and the product would have no picture."""
    old = image(cup, is_main=True)
    this = apply_all(
        uploaded(owner, file_of(A, mpn="M"), replace_pictures=True), owner
    )
    default_storage.delete(old.image.name)

    undone(this, owner)

    assert of(cup) == [(A, True)]
    cup.refresh_from_db()
    assert cup.mpn == ""


class TestAProductItMade:
    @pytest.fixture
    def content(self) -> bytes:
        Vat.objects.get_or_create(value=24)
        head = ["sku", "name_el", "price", "vat", "images"]
        return csv_file(head, ["new", "Νέο", 10, 24, f"{A} | {B}"])

    def test_its_own_pictures_do_not_keep_it(self, owner, sites, content):
        this = apply_all(uploaded(owner, content), owner)
        assert ProductImage.objects.count() == 2

        undone(this, owner)

        assert not Product.objects.filter(sku="new").exists()
        assert ProductImage.objects.count() == 0

    def test_one_added_by_hand_does(self, owner, sites, content):
        this = apply_all(uploaded(owner, content, publish_new=True), owner)
        image(Product.objects.get(sku="new"))

        undone(this, owner)

        assert Product.objects.get(sku="new").active is False
        assert ProductImage.objects.count() == 3

    def test_the_same_file_again(self, owner, sites, content):
        undone(apply_all(uploaded(owner, content), owner), owner)

        apply_all(uploaded(owner, content), owner)

        assert of(Product.objects.get(sku="new")) == [(A, True), (B, False)]
        assert sites.asked == [A, B, A, B]


def test_after_an_undo_nothing_is_fetched_any_more(owner, cup, sites):
    del sites.there[A]
    this = apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)
    assert this.can_go_on_with_pictures
    undone(this, owner)

    assert this.can_go_on_with_pictures is False
    with pytest.raises(NotNow, match="no pictures to try again"):
        imports.go_on_with_pictures(this.job_id)


def test_one_that_was_stopped_among_its_pictures(owner, cup, sites, settings):
    settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE = 1
    this = uploaded(owner, file_of(f"{A} | {B}", mpn="M"))
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )
    imports.apply_chunk(this.job_id)
    real = fetching._store

    def stopped(*args):
        done = real(*args)
        imports.stop(this.job_id)
        return done

    with mock.patch.object(fetching, "_store", stopped):
        imports.apply_chunk(this.job_id)
    assert of(cup) == [(A, True)]

    undone(this, owner)

    cup.refresh_from_db()
    assert (of(cup), cup.mpn) == ([], "")


def test_the_file_of_values_from_before_has_no_pictures(owner, cup, sites):
    this = apply_all(uploaded(owner, file_of(A)), owner)

    assert this.rows.written().exists() is False
