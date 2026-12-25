"""The pictures of one product in their places, once those of its row are
there.

An import changes what it saw at the check and nothing else
(``CatalogueImportRow.pictures_seen``): a picture that someone added, a text
they wrote or the main one they chose since then stays, also when a missing
picture is tried again days later.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from django.utils.translation import gettext_lazy as _

from core.cache.invalidation import mark_model_stale
from product.catalogue.pictures import IMAGES, alts_of
from product.enum.catalogue import CataloguePictureState
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportPicture,
    CatalogueImportRow,
)
from product.models.image import ProductImage
from product.models.product import Product

_KEPT = _(
    "Someone changed the pictures of this product after the check. What they "
    "did stays."
)


def before_of(main: ProductImage | None) -> dict[str, Any]:
    """What ``CatalogueImportRow.pictures_before`` starts as."""
    return {
        # The main one, and the one the import made it.
        "main": None if main is None else main.pk,
        "set_main": None,
        # The order, and the one the import made of it.
        "order": None,
        "set_order": None,
        # The id of each picture it added, to its file.
        "added": {},
        # ``snapshot`` of each it took away.
        "removed": [],
    }


def snapshot(image: ProductImage) -> dict[str, Any]:
    """What brings *image* back. Its file stays: this record names it, which
    the sweep of unused files reads."""
    return {
        "pk": image.pk,
        "image": image.image.name,
        "source_url": image.source_url,
        "source_sha256": image.source_sha256,
        "is_main": image.is_main,
        "sort_order": image.sort_order,
        "alts": alts_of(image),
    }


def put_in_order(ids: Sequence[int]) -> None:
    """Show the pictures *ids* of a product in this order."""
    for place, pk in enumerate(ids):
        ProductImage.objects.filter(pk=pk).update(sort_order=place)
    mark_model_stale(ProductImage)


class Arrangement:
    """The pictures of *product*, which the caller has locked, as *row*
    leaves them."""

    def __init__(
        self, this: CatalogueImport, row: CatalogueImportRow, product: Product
    ) -> None:
        self._this = this
        self._row = row
        self._entries = list(row.pictures.order_by("place"))
        self._images = {
            image.pk: image
            for image in product.images.order_by("sort_order", "pk")
            .select_for_update()
            .prefetch_related("translations")
        }
        seen: Mapping[str, Any] = row.pictures_seen or {}
        self._seen: Mapping[str, Mapping[str, Any]] = seen.get("images", {})
        self._seen_main: int | None = seen.get("main")
        self._main = next(
            (each for each in self._images.values() if each.is_main), None
        )
        self._before = row.pictures_before or before_of(self._main)
        self._ours = {entry.image_id for entry in self._entries}
        self._wrote: set[str] = set()
        self._kept_what_someone_did = False

    # -- what someone did since the check ---------------------------------

    def _text_seen(self, image: ProductImage, language: str) -> str:
        known = self._seen.get(str(image.pk), {"alts": {}})
        return known["alts"].get(language, "")

    def _is_file_seen(self, image: ProductImage) -> bool:
        known = self._seen.get(str(image.pk))
        return known is not None and known["image"] == image.image.name

    def _is_as_seen(self, image: ProductImage) -> bool:
        return self._is_file_seen(image) and self._seen[str(image.pk)][
            "alts"
        ] == alts_of(image)

    def _main_someone_chose(self) -> int | None:
        """The main one, when it is not the one from the check, nor one that
        the import made it."""
        if self._main is None or self._main.pk in (
            self._seen_main,
            self._before["set_main"],
        ):
            return None
        return self._main.pk

    # -- the texts ----------------------------------------------------------

    def _give_texts(self) -> None:
        """Give the pictures that were there the texts of the row."""
        for entry in self._entries:
            image = self._images.get(entry.image_id or 0)
            if image is None or entry.state != CataloguePictureState.THERE:
                continue
            held = alts_of(image)
            new = {}
            for language, text in entry.alts.items():
                now = held.get(language, "")
                if now == text:
                    continue
                if now == self._text_seen(image, language):
                    new[language] = text
                else:
                    self._kept_what_someone_did = True
            if not new:
                continue
            entry.alts_before = {
                language: held.get(language, "") for language in new
            } | entry.alts_before
            entry.save(update_fields=["alts_before"])
            self._write_texts(image, new)
            self._wrote.update(f"image_alt_{language}" for language in new)

    @staticmethod
    def _write_texts(image: ProductImage, texts: Mapping[str, str]) -> None:
        for language, text in texts.items():
            image.set_current_language(language)
            image.alt_text = text
        image.save()

    def _hand_over(
        self, old: ProductImage, entry: CatalogueImportPicture
    ) -> None:
        """Give the picture that was fetched again the texts of the *old* one,
        but for those the row has: what someone wrote or emptied since comes
        first."""
        held = alts_of(old)
        texts = {}
        for language in held.keys() | entry.alts.keys():
            now = held.get(language, "")
            if language not in entry.alts or now != self._text_seen(
                old, language
            ):
                texts[language] = now
        if not texts:
            return
        assert entry.image_id is not None
        self._write_texts(self._images[entry.image_id], texts)
        entry.alts = {
            language: text
            for language, text in (entry.alts | texts).items()
            if text
        }
        entry.save(update_fields=["alts"])

    # -- which go, and where the others are ----------------------------------

    def _fetched_again(self) -> dict[int, CatalogueImportPicture]:
        """The pictures that were changed at their source, each with the one
        that takes its place."""
        by_address = {
            entry.address: entry
            for entry in self._entries
            if entry.state == CataloguePictureState.ADDED
            and entry.image_id in self._images
        }
        return {
            pk: by_address[image.source_url]
            for pk, image in self._images.items()
            if pk not in self._ours
            and image.source_url in by_address
            and self._is_file_seen(image)
        }

    def _replaced(self) -> set[int]:
        """With "replace", all others that the check saw, once every one of
        the row's is there."""
        if not self._this.replace_pictures or None in self._ours:
            return set()
        others = self._images.keys() - self._ours
        going = {
            pk
            for pk in others
            if self._is_as_seen(self._images[pk])
            and pk != self._main_someone_chose()
        }
        if others - going:
            self._kept_what_someone_did = True
        return going

    def _in_order(
        self, again: Mapping[int, CatalogueImportPicture], going: set[int]
    ) -> list[int]:
        """The pictures that stay, as shoppers see them after the main one."""
        named = [
            entry.image_id
            for entry in self._entries
            if entry.image_id in self._images
        ]
        taking = {entry.image_id for entry in again.values()}
        if self._this.replace_pictures and None not in self._ours:
            return [
                *named,
                *(
                    pk
                    for pk in self._images
                    if pk not in going and pk not in named
                ),
            ]
        added = [
            entry.image_id
            for entry in self._entries
            if entry.state == CataloguePictureState.ADDED
            and entry.image_id in self._images
            and entry.image_id not in taking
        ]
        there = [
            again[pk].image_id if pk in again else pk
            for pk in self._images
            if pk not in added and pk not in taking
        ]
        return [pk for pk in [*there, *added] if pk is not None]

    def _choose_main(
        self, again: Mapping[int, CatalogueImportPicture], going: set[int]
    ) -> None:
        now, first = self._main, self._entries[0].image_id
        if first not in self._images:
            first = None
        if (theirs := self._main_someone_chose()) is not None:
            if theirs not in again:
                self._kept_what_someone_did |= first not in (None, theirs)
                return
            first = again[theirs].image_id
        if first is None and now is not None:
            if now.pk not in going:
                return
            if now.pk in again:
                first = again[now.pk].image_id
        chosen = self._images.get(first or 0) or next(
            (
                self._images[entry.image_id]
                for entry in self._entries
                if entry.image_id in self._images
            ),
            None,
        )
        if chosen is not None and not chosen.is_main:
            chosen.is_main = True
            chosen.save(update_fields=["is_main"])
            self._before["set_main"] = chosen.pk
            self._wrote.add(IMAGES)

    def _note_the_order(self) -> bool:
        """Keep the order from before the import. Returns whether nobody made
        another since the import put them in theirs."""
        if self._before["order"] is None:
            self._before["order"] = [
                pk
                for pk in self._images
                if str(pk) not in self._before["added"]
            ]
            return True
        made = self._before["set_order"]
        if made is None:
            return False
        return [pk for pk in made if pk in self._images] == [
            pk for pk in self._images if pk in made
        ]

    def apply(self) -> None:
        self._give_texts()
        nobody_moved_them = self._note_the_order()
        again = self._fetched_again()
        going = again.keys() | self._replaced()
        order = self._in_order(again, going)
        for pk, entry in again.items():
            self._hand_over(self._images[pk], entry)
        self._before["removed"] += [snapshot(self._images[pk]) for pk in going]
        self._choose_main(again, going)
        for pk in sorted(
            going,
            key=lambda pk: self._images[pk].sort_order or 0,
            reverse=True,
        ):
            self._images[pk].delete()
        # An undo gives the order back only from the one the import made.
        self._before["set_order"] = order if nobody_moved_them else None
        if order != [pk for pk in self._images if pk not in going]:
            put_in_order(order)
            self._wrote.add(IMAGES)
        if going or any(
            entry.state == CataloguePictureState.ADDED
            for entry in self._entries
        ):
            self._wrote.add(IMAGES)
        self._save()

    def _save(self) -> None:
        row = self._row
        row.pictures_before = self._before
        row.pictures_wait = False
        row.wrote = [*row.wrote, *sorted(self._wrote.difference(row.wrote))]
        if self._kept_what_someone_did:
            said = {"column": IMAGES, "text": str(_KEPT), "blocks": False}
            if said not in row.problems:
                row.problems = [*row.problems, said]
        row.save(
            update_fields=[
                "pictures_before",
                "pictures_wait",
                "wrote",
                "problems",
            ]
        )
