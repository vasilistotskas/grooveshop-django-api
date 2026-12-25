"""The pictures of a product, as an undo leaves them: those the import added
go, those it replaced come back, and so do the texts and the main one.

A picture that someone worked on since stays: one with another text or another
file, and one they made the main one."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from django.core.files.storage import default_storage

from product.catalogue import cells
from product.catalogue.arranging import put_in_order
from product.catalogue.cells import Stored, stored
from product.catalogue.pictures import alts_of
from product.managers.image import ORDERED_IMAGES
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportRow,
)
from product.models.image import ProductImage
from product.models.product import Product


@dataclass
class PicturesBack:
    """What an undo does to the pictures of one product."""

    #: As shoppers see them.
    images: Sequence[ProductImage]
    #: Those the import added, and nobody touched.
    goes: list[ProductImage] = field(default_factory=list)
    #: Those it took away (``arranging.snapshot``).
    comes: list[Mapping[str, Any]] = field(default_factory=list)
    #: The texts from before, by picture and language.
    texts: list[tuple[ProductImage, dict[str, str]]] = field(
        default_factory=list
    )
    #: The main one from before.
    main: int | None = None
    #: Whether the main one now is nobody's choice since the import.
    may_set_main: bool = False
    #: The order from before, by the ids of then, while nobody made another
    #: since the import.
    order: Sequence[int] | None = None
    #: Whether that is another order than now.
    is_moved: bool = False

    def __bool__(self) -> bool:
        return (
            bool(self.goes or self.comes or self.texts)
            or self.main is not None
            or self.is_moved
        )

    def in_order(self, ids: Sequence[int]) -> list[int]:
        """The pictures *ids*, by the ids of before, as they were; those that
        came since follow."""
        order = [pk for pk in self.order or () if pk in ids]
        return [*order, *(pk for pk in ids if pk not in order)]

    def change(self) -> tuple[Stored, Stored]:
        """The addresses of the pictures now, and after."""
        by_place = sorted(
            (each for each in self.images if each not in self.goes),
            key=lambda each: (each.sort_order or 0, each.pk),
        )
        urls = {each.pk: each.image.url for each in by_place if each.image}
        for each in self.comes:
            urls[each["pk"]] = default_storage.url(each["image"])
        main = self.main or next(
            (each.pk for each in by_place if each.is_main), None
        )
        if self.may_set_main:
            main = next(
                (each["pk"] for each in self.comes if each["is_main"]), main
            )
        after = self.in_order(list(urls))
        after.sort(key=lambda pk: pk != main)
        now = [each.image.url for each in self.images if each.image]
        return (
            stored(cells.ITEMS.write(now)),
            stored(cells.ITEMS.write([urls[pk] for pk in after])),
        )


def _untouched(
    images: Mapping[int, ProductImage], source: CatalogueImportRow
) -> set[int]:
    """The pictures of *images* that the import added by the row *source* and
    that are still as it left them."""
    before = source.pictures_before
    if before is None:
        return set()
    # Two addresses can be one picture: its texts are those of both.
    texts: dict[int, dict[str, str]] = {}
    for entry in source.pictures.all():
        if str(entry.image_id) in before["added"]:
            texts.setdefault(entry.image_id, {}).update(entry.alts)
    return {
        pk
        for pk, given in texts.items()
        if (image := images.get(pk)) is not None
        and image.image.name == before["added"][str(pk)]
        and alts_of(image) == given
        and (not image.is_main or pk == before["set_main"])
    }


def untouched_of(
    source: CatalogueImport, product_ids: Collection[int]
) -> list[int]:
    """The pictures of the products *product_ids* that the import *source*
    added and nobody touched: no use of a product it made."""
    images = (
        ProductImage.objects.filter(product__in=product_ids)
        .prefetch_related("translations")
        .in_bulk()
    )
    return [
        pk
        for row in source.rows.filter(
            product_id__in=product_ids, pictures_before__isnull=False
        ).prefetch_related("pictures")
        for pk in _untouched(images, row)
    ]


def pictures_from_before(
    product: Product, source: CatalogueImportRow
) -> PicturesBack:
    """What *source*, a row of the import, did to the pictures of *product*
    and can go back now. Nothing while the file of one it took away is not
    there: the product would be left without a picture."""
    images = list(
        product.images.order_by(*ORDERED_IMAGES).prefetch_related(
            "translations"
        )
    )
    back = PicturesBack(images)
    before = source.pictures_before
    if before is None:
        return back
    by_id = {each.pk: each for each in images}
    held_names = {each.image.name for each in images}
    comes = [
        each for each in before["removed"] if each["image"] not in held_names
    ]
    if not all(default_storage.exists(each["image"]) for each in comes):
        return back
    back.comes = comes
    untouched = _untouched(by_id, source)
    back.goes = [each for each in images if each.pk in untouched]
    for entry in source.pictures.all():
        image = by_id.get(entry.image_id or 0)
        if image is None or str(image.pk) in before["added"]:
            continue
        held = alts_of(image)
        texts = {
            language: text
            for language, text in entry.alts_before.items()
            if held.get(language, "") == entry.alts.get(language, "")
        }
        if texts:
            back.texts.append((image, texts))
    now = next((each for each in images if each.is_main), None)
    back.may_set_main = (
        now is None or now in back.goes or now.pk == before["set_main"]
    )
    main = by_id.get(before["main"] or 0)
    if (
        back.may_set_main
        and main is not None
        and not main.is_main
        and main not in back.goes
    ):
        back.main = main.pk
    _order_from_before(back, before)
    return back


def _order_from_before(back: PicturesBack, before: Mapping[str, Any]) -> None:
    if before["set_order"] is None:
        return
    now = [
        each.pk
        for each in sorted(
            back.images, key=lambda each: (each.sort_order or 0, each.pk)
        )
    ]
    left = [pk for pk in before["set_order"] if pk in now]
    if left != [pk for pk in now if pk in left]:
        # Someone made another since.
        return
    back.order = before["order"]
    gone = {each.pk for each in back.goes}
    stay = [pk for pk in now if pk not in gone]
    back.is_moved = back.in_order(stay) != stay


def put_pictures_back(product: Product, back: PicturesBack) -> None:
    """Do it, in the transaction of the caller, who has *product* locked."""
    for image in sorted(
        back.goes, key=lambda each: each.sort_order or 0, reverse=True
    ):
        image.delete()
    for image, texts in back.texts:
        for language, text in texts.items():
            image.set_current_language(language)
            image.alt_text = text
        image.save()
    #: The id of each that comes back, to the one it had.
    before_ids: dict[int, int] = {}
    for each in back.comes:
        image = ProductImage(
            product=product,
            image=each["image"],
            source_url=each["source_url"],
            source_sha256=each["source_sha256"],
        )
        for language, text in each["alts"].items():
            image.set_current_language(language)
            image.alt_text = text
        image.is_main = each["is_main"] and back.may_set_main
        image.save()
        before_ids[image.pk] = each["pk"]
    if back.order is not None and (back.comes or back.is_moved):
        now = {
            before_ids.get(pk, pk): pk
            for pk in product.images.order_by("sort_order", "pk").values_list(
                "pk", flat=True
            )
        }
        put_in_order([now[pk] for pk in back.in_order(list(now))])
    left = product.images.order_by(*ORDERED_IMAGES)
    main = (
        left.filter(pk=back.main).first()
        if back.main is not None
        else left.first()
    )
    if main is not None and not main.is_main:
        main.is_main = True
        main.save(update_fields=["is_main"])
