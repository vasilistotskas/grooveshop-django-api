"""The pictures of a product, as an undo leaves them: those the import added
go, those it replaced come back, and so do the texts and the main one.

A picture that someone gave another text since stays, as any other edit."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from django.core.files.storage import default_storage
from django.db.models import F

from product.catalogue import cells
from product.catalogue.cells import Stored, stored
from product.catalogue.pictures import alts_of
from product.enum.catalogue import CataloguePictureState
from product.managers.image import ORDERED_IMAGES
from product.models.catalogue_import import (
    CatalogueImportPicture,
    CatalogueImportRow,
)
from product.models.image import ProductImage
from product.models.product import Product


@dataclass
class PicturesBack:
    """What an undo does to the pictures of one product."""

    images: Sequence[ProductImage]
    #: Those the import added, and nobody touched.
    goes: list[ProductImage] = field(default_factory=list)
    #: Those it replaced, whose files are still there.
    comes: list[Mapping[str, Any]] = field(default_factory=list)
    #: The texts from before, by picture and language.
    texts: list[tuple[ProductImage, dict[str, str]]] = field(
        default_factory=list
    )
    #: The main one from before.
    main: int | None = None
    #: Whether the main one now is nobody's choice since the import.
    may_set_main: bool = False

    def __bool__(self) -> bool:
        return bool(self.goes or self.comes or self.texts) or (
            self.main is not None
        )

    def change(self) -> tuple[Stored, Stored]:
        """The addresses of the pictures now, and after."""
        after = [each for each in self.images if each not in self.goes]
        if self.main is not None:
            after.sort(key=lambda each: each.pk != self.main)
        names = [each.image.url for each in after if each.image]
        for each in self.comes:
            url = default_storage.url(each["image"])
            is_main = each["is_main"] and self.may_set_main
            names.insert(0 if is_main else len(names), url)
        now = [each.image.url for each in self.images if each.image]
        return (
            stored(cells.ITEMS.write(now)),
            stored(cells.ITEMS.write(names)),
        )


def pictures_from_before(
    product: Product, source: CatalogueImportRow
) -> PicturesBack:
    """What *source*, a row of the import, did to the pictures of *product*
    and can go back now."""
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
    for entry in source.pictures.all():
        image = by_id.get(entry.image_id or 0)
        if image is None:
            continue
        held = alts_of(image)
        if entry.state == CataloguePictureState.ADDED:
            if held == entry.alts:
                back.goes.append(image)
            continue
        texts = {
            language: text
            for language, text in entry.alts_before.items()
            if held.get(language, "") == entry.alts.get(language, "")
        }
        if texts:
            back.texts.append((image, texts))
    held_names = {each.image.name for each in images}
    back.comes = [
        each
        for each in before["removed"]
        if each["image"] not in held_names
        and default_storage.exists(each["image"])
    ]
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
    return back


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
    for each in sorted(back.comes, key=lambda each: each["sort_order"] or 0):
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
        # In its own place, before what has it now.
        place = each["sort_order"] or 0
        product.images.filter(sort_order__gte=place).exclude(
            pk=image.pk
        ).update(sort_order=F("sort_order") + 1)
        ProductImage.objects.filter(pk=image.pk).update(sort_order=place)
    left = product.images.order_by(*ORDERED_IMAGES)
    main = (
        left.filter(pk=back.main).first()
        if back.main is not None
        else left.first()
    )
    if main is not None and not main.is_main:
        main.is_main = True
        main.save(update_fields=["is_main"])


def added_by(import_id: int) -> Any:
    """The ids of the pictures that an import added: no use of a product it
    made."""
    return CatalogueImportPicture.objects.filter(
        catalogue_import=import_id, state=CataloguePictureState.ADDED
    ).values("image_id")
