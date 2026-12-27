"""What a row of an uploaded file says of its product's pictures, and what
each of them would be: there already, or still to be stored.

Nothing is opened here. An address is only looked at, and compared with the
pictures the product has.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation, ValidationError
from django.core.files.storage import default_storage
from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core.net.safe_fetch import UnsafeUrlError, check_url
from core.utils.rich_text_images import media_name
from core.utils.translations import parler_options, translation_rows
from product.catalogue import cells
from product.catalogue.cells import Stored, stored
from product.catalogue.checked import CLEAR, Checked
from product.models.catalogue_import import PICTURE_COLUMNS
from product.models.image import ProductImage
from product.models.product import Product

IMAGES = "images"
#: Column to its language.
ALTS = {f"image_alt_{code}": code for code, _name in settings.LANGUAGES}
KEYS = frozenset(PICTURE_COLUMNS)

_ADDRESS: models.Field = ProductImage.source_url.field
#: What the text of a picture is held to.
ALT = parler_options(ProductImage).root_model._meta.get_field("alt_text")

NO_ADDRESS = _("This is not a web address.")
#: Said of every address that is refused, whatever the reason: which names
#: and addresses there are inside is nobody's to find out with a file.
REFUSED = _("This address cannot be opened.")


@dataclass
class Picture:
    """A picture that a row names."""

    address: str
    #: Language to its text, of those the row gives.
    alts: dict[str, str] = field(default_factory=dict)
    #: The picture of the product that it is, if it is there.
    image_id: int | None = None
    #: Why it cannot be had, when that shows without opening it.
    why: str = ""
    #: Where it would be fetched from, if it would.
    site: str = ""


def alts_of(image: ProductImage) -> dict[str, str]:
    """The texts of *image* that are not empty, by language."""
    return {
        text.language_code: text.alt_text
        for text in translation_rows(image).all()
        if text.alt_text
    }


def own_file(address: str) -> str | None:
    """The stored upload of this store that *address* is, if there is one."""
    name = media_name(address)
    if name is None or not name.startswith("uploads/"):
        return None
    if ".." in PurePosixPath(name).parts:
        return None
    try:
        return name if default_storage.exists(name) else None
    except SuspiciousFileOperation, ValueError, OSError:
        return None


def seen(images: Sequence[ProductImage]) -> dict[str, Any]:
    """*images* as ``CatalogueImportRow.pictures_seen`` keeps them."""
    return {
        "main": next((each.pk for each in images if each.is_main), None),
        "images": {
            str(each.pk): {"image": each.image.name, "alts": alts_of(each)}
            for each in images
        },
    }


def listed(images: Sequence[ProductImage]) -> Stored:
    """The cell of *images*, as an export writes it."""
    return stored(
        cells.ITEMS.write([each.image.url for each in images if each.image])
    )


def _problem_of(address: str) -> StrOrPromise:
    try:
        _ADDRESS.clean(address, None)
    except ValidationError:
        return NO_ADDRESS
    try:
        check_url(address)
    except UnsafeUrlError:
        return REFUSED
    return ""


class Pictures:
    """Reads the picture columns of the rows of one file."""

    def __init__(self, *, replace: bool, refetch: bool) -> None:
        self._replace = replace
        self._refetch = refetch
        #: The addresses the file wants something new from. The variations of
        #: a product share theirs, and what is fetched once counts once.
        self.wanted: set[str] = set()

    def read(
        self, row: Checked, product: Product | None, values: dict[str, Any]
    ) -> None:
        """Take the picture columns out of *values* and put what they change
        on *row*."""
        given = {key: values.pop(key) for key in KEYS if key in values}
        if not given:
            return
        if any(value == CLEAR for value in given.values()):
            key = next(key for key, value in given.items() if value == CLEAR)
            row.error(key, _("This cannot be emptied."))
            return
        pictures = self._named(row, given)
        if pictures is None:
            return
        images = list(product.images.all()) if product else []
        self._match(pictures, images)
        wanted = [each for each in pictures if each.image_id is None]
        limit = settings.CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW
        if len(wanted) > limit:
            row.error(
                IMAGES,
                _("At most %(limit)d new pictures fit in a row.")
                % {"limit": limit},
            )
            return
        if not self._put_changes(row, pictures, images, is_new=product is None):
            return
        self.wanted.update(each.address for each in wanted)
        row.pictures = pictures
        row.pictures_seen = seen(images)
        for place, each in enumerate(pictures, start=1):
            if each.why:
                row.warning(
                    IMAGES,
                    _("Picture %(place)d: %(why)s")
                    % {"place": place, "why": each.why},
                )
        if without := sum(1 for each in wanted if not each.alts):
            row.warning(
                IMAGES,
                (
                    _(
                        "%(count)d new pictures have no text. It is what a "
                        "screen reader reads."
                    )
                    if row.called
                    else _(
                        "%(count)d new pictures have no text (image_alt). It "
                        "is what a screen reader reads."
                    )
                )
                % {"count": without},
            )

    @staticmethod
    def _named(
        row: Checked, given: Mapping[str, Sequence[str]]
    ) -> list[Picture] | None:
        """The pictures the cells name; ``None`` once a problem is told."""
        addresses = [each.strip() for each in given.get(IMAGES, ())]
        while addresses and not addresses[-1]:
            addresses.pop()
        if not all(addresses):
            row.error(IMAGES, _("One of the pictures has no address."))
            return None
        if len(set(addresses)) < len(addresses):
            row.error(IMAGES, _("The same address is there twice."))
            return None
        pictures = [Picture(address) for address in addresses]
        for key, texts in given.items():
            if key == IMAGES:
                continue
            for place, text in enumerate(map(cells.tidy, texts)):
                if not text:
                    continue
                if place >= len(pictures):
                    row.error(
                        key,
                        _(
                            "There are more texts than pictures. Keep the "
                            "column images beside this one."
                        ),
                    )
                    return None
                if not row.holds_to(key, ALT, text):
                    return None
                pictures[place].alts[ALTS[key]] = text
        return pictures

    def _match(
        self, pictures: Sequence[Picture], images: Sequence[ProductImage]
    ) -> None:
        by_name = {each.image.name: each.pk for each in images if each.image}
        by_source = {
            each.source_url: each.pk for each in images if each.source_url
        }
        for picture in pictures:
            name = own_file(picture.address)
            if name is not None:
                picture.image_id = by_name.get(name)
                continue
            if not self._refetch:
                picture.image_id = by_source.get(picture.address)
            if picture.image_id is None:
                picture.why = str(_problem_of(picture.address))
                if not picture.why:
                    picture.site = urlsplit(picture.address).hostname or ""

    def _put_changes(
        self,
        row: Checked,
        pictures: Sequence[Picture],
        images: Sequence[ProductImage],
        *,
        is_new: bool,
    ) -> bool:
        """Put on *row* what the pictures change; returns whether they do."""
        if not pictures:
            return False
        named = [each.image_id for each in pictures]
        before = [each.pk for each in images]
        moves = named != before if self._replace else named[:1] != before[:1]
        if None in named or moves:
            urls = [each.address for each in pictures]
            if not self._replace:
                # The first is the main one, those that are there keep their
                # order, and the new ones follow.
                main, *others = pictures
                urls = [
                    main.address,
                    *(
                        each.image.url
                        for each in images
                        if each.pk != main.image_id and each.image
                    ),
                    *(each.address for each in others if not each.image_id),
                ]
            row.changes[IMAGES] = (
                None if is_new else listed(images),
                stored(cells.ITEMS.write(urls)),
            )
        held = {each.pk: alts_of(each) for each in images}
        for key, language in ALTS.items():
            now = [held.get(pk, {}).get(language, "") for pk in named]
            then = [
                each.alts.get(language) or text
                for each, text in zip(pictures, now, strict=True)
            ]
            if now != then:
                row.changes[key] = (
                    None if is_new else stored(cells.ITEMS.write(now)),
                    stored(cells.ITEMS.write(then)),
                )
        return not KEYS.isdisjoint(row.changes)
