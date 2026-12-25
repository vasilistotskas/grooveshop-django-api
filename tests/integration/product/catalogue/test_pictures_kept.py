"""What someone does to a product's pictures after the check stays, however
late a picture of the import comes."""

from __future__ import annotations

import pytest

from product.catalogue import imports
from product.models import CatalogueImport, Product, ProductImage
from tests.integration.product.catalogue.sites import (
    A,
    B,
    C,
    file_of,
    image,
    of,
    picture,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    apply_the_rest,
    rows_of,
    told,
    undone,
    uploaded,
)

pytestmark = pytest.mark.usefixtures("media")

KEPT = (
    "images",
    (
        "Someone changed the pictures of this product after the check. What "
        "they did stays."
    ),
)


def with_text(this: ProductImage, text: str) -> ProductImage:
    this.set_current_language("el")
    this.alt_text = text
    this.save()
    return this


def text_of(this: ProductImage) -> str:
    return this.translations.get(language_code="el").alt_text


def order(of_product: Product) -> list[int]:
    return list(
        of_product.images.order_by("sort_order", "pk").values_list(
            "pk", flat=True
        )
    )


def try_again(this: CatalogueImport) -> None:
    imports.go_on_with_pictures(this.job_id)
    apply_the_rest(this)


class TestReplace:
    def test_a_picture_added_after_the_check_stays(self, owner, cup, sites):
        image(cup, is_main=True)
        this = uploaded(owner, file_of(A), replace_pictures=True)
        theirs = image(cup, "white")

        apply_all(this, owner)

        assert of(cup) == [(A, True), (theirs.image.name, False)]
        assert KEPT in told(rows_of(this)[0])

    def test_so_does_one_whose_text_was_written(self, owner, cup, sites):
        old = image(cup, is_main=True)
        this = uploaded(owner, file_of(A), replace_pictures=True)
        with_text(old, "γραμμένο")

        apply_all(this, owner)

        assert (old.image.name, False) in of(cup)
        assert KEPT in told(rows_of(this)[0])

    def test_also_days_later(self, owner, cup, sites):
        old = image(cup, is_main=True)
        there = sites.there.pop(B)
        this = apply_all(
            uploaded(owner, file_of(f"{A} | {B}"), replace_pictures=True),
            owner,
        )
        theirs = image(cup, "white")
        sites.there[B] = there

        try_again(this)

        names = [name for name, _main in of(cup)]
        assert names == [A, B, theirs.image.name]
        assert old.image.name not in names

    def test_nothing_is_said_when_nobody_did_anything(self, owner, cup, sites):
        image(cup, is_main=True)

        this = apply_all(
            uploaded(owner, file_of(A), replace_pictures=True), owner
        )

        assert of(cup) == [(A, True)]
        assert KEPT not in told(rows_of(this)[0])


class TestTexts:
    def test_one_written_after_the_check_stays(self, owner, cup, sites):
        old = with_text(image(cup, is_main=True), "παλιό")
        this = uploaded(owner, file_of(old.image.url, image_alt_el="αρχείο"))
        with_text(old, "με το χέρι")

        apply_all(this, owner)

        assert text_of(cup.images.get()) == "με το χέρι"
        assert KEPT in told(rows_of(this)[0])


class TestTheMainOne:
    def test_one_chosen_after_the_check_stays(self, owner, cup, sites):
        image(cup, is_main=True)
        chosen = image(cup, "white")
        this = uploaded(owner, file_of(A))
        chosen.is_main = True
        chosen.save()

        apply_all(this, owner)

        assert of(cup)[0] == (chosen.image.name, True)
        assert KEPT in told(rows_of(this)[0])

    def test_an_undo_leaves_one_chosen_after_the_import(
        self, owner, cup, sites
    ):
        image(cup, is_main=True)
        chosen = image(cup, "white")
        this = apply_all(uploaded(owner, file_of(A)), owner)
        chosen.refresh_from_db()
        chosen.is_main = True
        chosen.save()

        undone(this, owner)

        assert of(cup)[0] == (chosen.image.name, True)
        assert len(of(cup)) == 2

    def test_an_undo_leaves_it_over_one_that_comes_back(
        self, owner, cup, sites
    ):
        old = image(cup, is_main=True)
        this = apply_all(
            uploaded(owner, file_of(A), replace_pictures=True), owner
        )
        chosen = image(cup, "white")
        chosen.is_main = True
        chosen.save()

        undone(this, owner)

        assert of(cup) == [
            (chosen.image.name, True),
            (old.image.name, False),
        ]


class TestFetchedAgain:
    @pytest.fixture
    def three(self, owner, cup, sites) -> list[int]:
        """A, B and C from their addresses, B with a text."""
        apply_all(uploaded(owner, file_of(f"{A} | {B} | {C}")), owner)
        with_text(cup.images.get(source_url=B), "με το χέρι")
        return order(cup)

    def names(self, cup) -> list[str]:
        return [ProductImage.objects.get(pk=pk).source_url for pk in order(cup)]

    def test_a_changed_one_takes_the_place_and_the_text(
        self, owner, cup, sites, three
    ):
        sites.there[B] = picture("yellow")

        this = apply_all(
            uploaded(owner, file_of(B), refetch_pictures=True), owner
        )

        assert self.names(cup) == [A, B, C]
        new = cup.images.get(source_url=B)
        assert new.pk not in three
        assert text_of(new) == "με το χέρι"

        undone(this, owner)

        assert self.names(cup) == [A, B, C]
        back = cup.images.get(source_url=B)
        assert (back.pk != new.pk, text_of(back)) == (True, "με το χέρι")

    def test_a_text_of_the_file_comes_first(self, owner, cup, sites, three):
        sites.there[B] = picture("yellow")

        apply_all(
            uploaded(
                owner, file_of(B, image_alt_el="αρχείο"), refetch_pictures=True
            ),
            owner,
        )

        assert text_of(cup.images.get(source_url=B)) == "αρχείο"

    def test_but_not_before_one_written_since_the_check(
        self, owner, cup, sites, three
    ):
        sites.there[B] = picture("yellow")
        this = uploaded(
            owner, file_of(B, image_alt_el="αρχείο"), refetch_pictures=True
        )
        with_text(cup.images.get(source_url=B), "νεότερο")

        apply_all(this, owner)

        assert text_of(cup.images.get(source_url=B)) == "νεότερο"

    def test_a_changed_main_one_stays_the_main_one(
        self, owner, cup, sites, three
    ):
        """Also when the first of the row does not come."""
        sites.there[A] = picture("yellow")
        missing = "https://img.example.com/none.png"

        apply_all(
            uploaded(owner, file_of(f"{missing} | {A}"), refetch_pictures=True),
            owner,
        )

        assert of(cup) == [(A, True), (B, False), (C, False)]
        assert cup.images.get(source_url=A).pk not in three
