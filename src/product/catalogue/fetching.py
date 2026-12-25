"""The pictures of an import: fetched from their addresses once its rows are
applied, each stored on its product in a transaction of its own.

The download and the work on the picture happen outside the transaction. What
became of a picture is written with it, so whoever goes on (after a worker
that died, a message twice, a deploy) goes on at the next. Once every picture
of a row is dealt with, the row's pictures are put in their places
(``_arrange``): the main one, the texts, and with "replace" the old ones go.

An address is someone else's word (``core.net.safe_fetch``), so none is
written to a log, and one that is refused is never told why.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError, transaction
from django.db.models import F, Q
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core.memory import at_most_more
from core.net.safe_fetch import (
    FetchedResponse,
    FetchError,
    FetchStatusError,
    FetchTemporaryError,
    FetchTimeoutError,
    ResponseTooLargeError,
    TooManyRedirectsError,
    safe_fetch,
)
from core.uploads import (
    image_limits,
    prepare_servable_image,
    validate_servable_image,
)
from product.catalogue import locks
from product.catalogue.changes import ProductGone, locked
from product.catalogue.pictures import (
    IMAGES,
    REFUSED,
    alts_of,
    own_file,
)
from product.enum.catalogue import CataloguePictureState, CatalogueRowState
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportPicture,
    CatalogueImportRow,
)
from product.models.image import PRODUCT_IMAGE_FORMATS, ProductImage

logger = logging.getLogger(__name__)

#: One store fetches at a time: a large photo takes as much memory as a check,
#: and downloads must not hold the workers that other work waits for.
TURN = "catalogue-pictures"
#: How long a store fetches before it leaves the turn to another, how long it
#: leaves it for, and how often one that waits asks: within every pause.
CHUNK_SECONDS = 60
PAUSE = timedelta(seconds=6)
TURN_AGAIN_AFTER = timedelta(seconds=5)
#: Looked through for the next downloads, so that one slow site at the front
#: does not hold up the others.
LOOKED_THROUGH = 200

_DONE = (CatalogueRowState.APPLIED, CatalogueRowState.PARTLY)

NO_PICTURE = _("There is no picture at this address.")
NOT_THERE = _("The address did not answer. Try again later.")
TOO_SLOW = _("The address took too long to answer.")
AROUND = _("The address leads from one to another without an end.")
GONE = _("The product was deleted.")
NO_ROOM = _("The pictures of one import are together at most %(limit)d MB.")
WRONG = _("Something went wrong with this picture.")


@dataclass(frozen=True)
class _Kept:
    """A picture as it is to be stored."""

    sha256: str
    size: int
    #: The upload this store has already, or else the new file.
    name: str = ""
    file: ContentFile | None = None
    #: What the new file is called.
    file_name: str = ""


def pending(this: CatalogueImport) -> bool:
    """Whether a row that was applied still has pictures to do."""
    return this.rows.filter(pictures_wait=True, state__in=_DONE).exists()


def go_on(this: CatalogueImport) -> bool:
    """Deal with the next pictures of an import, for about
    ``CHUNK_SECONDS``. Returns ``False``, nothing more done, when the import
    has ended."""
    until = time.monotonic() + CHUNK_SECONDS
    with ThreadPoolExecutor(
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE
    ) as downloads:
        while time.monotonic() < until:
            if not _arrange_those_ready(this):
                return False
            batch = _next(this)
            if not batch:
                break
            for picture, found in _found(this, downloads, batch):
                if not _deal_with(this, picture, found):
                    return False
            _count(this)
            if not locks.touch(this):
                return False
    return _arrange_those_ready(this)


def _next(this: CatalogueImport) -> list[CatalogueImportPicture]:
    """The next pictures to fetch at once, few of them from one site."""
    batch: list[CatalogueImportPicture] = []
    of_site: Counter[str | None] = Counter()
    addresses: set[str] = set()
    for picture in (
        this.pictures.all().waiting().select_related("row")[:LOOKED_THROUGH]
    ):
        site = urlsplit(picture.address).hostname
        if picture.address in addresses:
            # It has the file of the first, once that is stored.
            continue
        if of_site[site] < settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE_OF_SITE:
            of_site[site] += 1
            batch.append(picture)
            addresses.add(picture.address)
        if len(batch) == settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE:
            break
    return batch


def _fetched_already(
    this: CatalogueImport, batch: Sequence[CatalogueImportPicture]
) -> dict[str, str]:
    """Address to file of the pictures this import fetched for another
    product: the variations of one have the same, and share them."""
    added = dict(
        this.pictures.filter(
            state=CataloguePictureState.ADDED,
            address__in={picture.address for picture in batch},
        ).values_list("image_id", "address")
    )
    return {
        added[pk]: name
        for pk, name in ProductImage.objects.filter(pk__in=added).values_list(
            "pk", "image"
        )
        if name and default_storage.exists(name)
    }


def _found(
    this: CatalogueImport,
    downloads: ThreadPoolExecutor,
    batch: Sequence[CatalogueImportPicture],
) -> list[tuple[CatalogueImportPicture, Any]]:
    """Each picture with what is at its address: the name of a file this
    store has, a response, or the error. The threads touch no database."""
    most = image_limits().largest_file_bytes
    found: dict[int, Any] = {}
    asked = {}
    fetched = _fetched_already(this, batch)
    for picture in batch:
        name = own_file(picture.address) or fetched.get(picture.address)
        if name is not None:
            found[picture.pk] = name
        else:
            asked[picture.pk] = downloads.submit(
                safe_fetch, picture.address, max_bytes=most
            )
    for pk, answer in asked.items():
        found[pk] = answer.exception() or answer.result()
    return [(picture, found[picture.pk]) for picture in batch]


def _why(error: BaseException) -> StrOrPromise:
    """What a person reads of a download that failed."""
    if isinstance(error, FetchStatusError):
        return _("The address answered %(status)d.") % {"status": error.status}
    if isinstance(error, ResponseTooLargeError):
        return _("The file is larger than %(limit)d MB.") % {
            "limit": image_limits().largest_file_bytes // 1024**2
        }
    if isinstance(error, TooManyRedirectsError):
        return AROUND
    if isinstance(error, FetchTimeoutError):
        return TOO_SLOW
    if isinstance(error, FetchTemporaryError):
        return NOT_THERE
    if isinstance(error, FetchError):
        return REFUSED
    return WRONG


def _deal_with(
    this: CatalogueImport, picture: CatalogueImportPicture, found: Any
) -> bool:
    """Store one picture, or say why not. Returns ``False``, nothing done,
    when the import has ended."""
    failed: StrOrPromise
    try:
        if isinstance(found, BaseException):
            if (
                isinstance(found, ConnectionError | TimeoutError)
                and picture.tries == 0
            ):
                # Once more, after the others.
                CatalogueImportPicture.objects.filter(pk=picture.pk).update(
                    tries=1
                )
                return True
            if not isinstance(found, FetchError):
                # Without the error itself: it can quote the address.
                logger.error(
                    "Picture %s of catalogue import %s: %s",
                    picture.pk,
                    this.job_id,
                    type(found).__name__,
                )
            failed = _why(found)
        else:
            kept = (
                _stored_already(found)
                if isinstance(found, str)
                else _prepared(picture, found)
            )
            return _store(this, picture, kept)
    except ValidationError as error:
        failed = (
            NO_PICTURE
            if error.code == "invalid_image"
            else " ".join(error.messages)
        )
    except MemoryError:
        failed = _("The picture is too large to be worked on.")
    except ProductGone:
        failed = GONE
    except OperationalError as error:
        if not locks.waited_too_long(error):
            raise
        failed = _("Something else was changing the product.")
    except locks.NOT_ABOUT_ONE:
        raise
    except Exception:
        logger.exception(
            "Picture %s of catalogue import %s could not be stored",
            picture.pk,
            this.job_id,
        )
        failed = WRONG
    return _fail(this, picture, str(failed))


@transaction.atomic
def _fail(
    this: CatalogueImport, picture: CatalogueImportPicture, why: str
) -> bool:
    if not locks.goes_on(this):
        return False
    CatalogueImportPicture.objects.filter(
        pk=picture.pk, state=CataloguePictureState.WAITING
    ).update(state=CataloguePictureState.FAILED, why=why)
    return True


# -- the file ---------------------------------------------------------------


def _file_name(address: str, extension: str) -> str:
    """A name a person knows it by, with the extension of what it is."""
    stem = PurePosixPath(unquote(urlsplit(address).path)).stem
    return f"{stem or 'picture'}.{extension}"


def _prepared(
    picture: CatalogueImportPicture, fetched: FetchedResponse
) -> _Kept:
    """The downloaded file by the one rule of uploads: a picture the media
    service serves, small enough, without a position. Raises
    ``ValidationError``."""
    upload = SimpleUploadedFile("picture", fetched.content)
    with at_most_more(settings.CATALOGUE_IMPORT_MAX_MEMORY_BYTES):
        file, source = prepare_servable_image(
            upload, formats=PRODUCT_IMAGE_FORMATS, allow_svg=False
        )
        file.seek(0)
        content = file.read()
    extension = "jpg" if source.format == "jpeg" else source.format
    return _Kept(
        sha256=hashlib.sha256(content).hexdigest(),
        size=len(content),
        file=ContentFile(content),
        file_name=_file_name(picture.address, extension),
    )


def _stored_already(name: str) -> _Kept:
    """The upload *name* of this store, which a second row can share."""
    with default_storage.open(name) as file:
        validate_servable_image(file, formats=PRODUCT_IMAGE_FORMATS)
        file.seek(0)
        return _Kept(
            sha256=hashlib.sha256(file.read()).hexdigest(), size=0, name=name
        )


@transaction.atomic
def _store(
    this: CatalogueImport, picture: CatalogueImportPicture, kept: _Kept
) -> bool:
    """Put the picture on its product, unless it has it by now."""
    if not locks.goes_on(this):
        return False
    entry = (
        CatalogueImportPicture.objects.select_for_update()
        .filter(pk=picture.pk, state=CataloguePictureState.WAITING)
        .first()
    )
    if entry is None:
        # Another copy of the task was here.
        return True
    locks.limit_waits()
    row = CatalogueImportRow.objects.select_for_update().get(pk=picture.row_id)
    product = locked(row.product_id)
    same = product.images.filter(
        Q(source_sha256=kept.sha256) | Q(image=kept.name)
        if kept.name
        else Q(source_sha256=kept.sha256)
    ).first()
    if same is not None:
        entry.state, entry.image_id = CataloguePictureState.THERE, same.pk
    else:
        if not _has_room(this, kept.size):
            return _fail(
                this,
                picture,
                str(NO_ROOM)
                % {
                    "limit": settings.CATALOGUE_IMPORT_MAX_PICTURES_BYTES
                    // 1024**2
                },
            )
        # At once, for a stop may leave the rest: what an undo needs, and a
        # main picture for a product that has none.
        main = product.images.filter(is_main=True).first()
        if row.pictures_before is None:
            row.pictures_before = _before(main)
            row.wrote = [*row.wrote, IMAGES]
            row.save(update_fields=["pictures_before", "wrote"])
        image = ProductImage(
            product=product,
            is_main=main is None,
            source_url="" if own_file(picture.address) else picture.address,
            source_sha256=kept.sha256,
        )
        if kept.name:
            image.image = kept.name
        else:
            assert kept.file is not None
            image.image.save(kept.file_name, kept.file, save=False)
        for language, text in picture.alts.items():
            image.set_current_language(language)
            image.alt_text = text
        image.save()
        entry.state, entry.image_id = CataloguePictureState.ADDED, image.pk
    entry.why = ""
    entry.save(update_fields=["state", "image_id", "why"])
    return True


def _has_room(this: CatalogueImport, size: int) -> bool:
    """Count *size* on the import, if it still fits."""
    return bool(
        CatalogueImport.objects.filter(
            pk=this.pk,
            pictures_bytes__lte=settings.CATALOGUE_IMPORT_MAX_PICTURES_BYTES
            - size,
        ).update(pictures_bytes=F("pictures_bytes") + size)
    )


# -- in their places --------------------------------------------------------


def _before(main: ProductImage | None) -> dict[str, Any]:
    """What ``CatalogueImportRow.pictures_before`` starts as."""
    return {"main": None if main is None else main.pk, "removed": []}


def snapshot(image: ProductImage) -> dict[str, Any]:
    """What brings *image* back. Its file stays: this record names it, which
    the sweep of unused files reads."""
    return {
        "image": image.image.name,
        "source_url": image.source_url,
        "source_sha256": image.source_sha256,
        "is_main": image.is_main,
        "sort_order": image.sort_order,
        "alts": alts_of(image),
    }


def _arrange_those_ready(this: CatalogueImport) -> bool:
    """Arrange the pictures of the rows that wait for no more of them.
    Returns ``False`` when the import has ended."""
    ready = (
        this.rows.filter(pictures_wait=True, state__in=_DONE)
        .exclude(pictures__state=CataloguePictureState.WAITING)
        .order_by("number")
    )
    for row_id in list(ready.values_list("pk", flat=True)):
        try:
            if not _arrange(this, row_id):
                return False
        except ProductGone:
            CatalogueImportRow.objects.filter(pk=row_id).update(
                pictures_wait=False
            )
        except OperationalError as error:
            if not locks.waited_too_long(error):
                raise
            # Whoever has the product now lets go: it is asked again.
    return True


@transaction.atomic
def _arrange(this: CatalogueImport, row_id: int) -> bool:
    if not locks.goes_on(this):
        return False
    row = (
        CatalogueImportRow.objects.select_for_update()
        .filter(pk=row_id, pictures_wait=True)
        .first()
    )
    if row is None:
        return True
    locks.limit_waits()
    product = locked(row.product_id)
    images = {
        image.pk: image
        for image in product.images.order_by("sort_order", "pk")
        .select_for_update()
        .prefetch_related("translations")
    }
    entries = list(row.pictures.order_by("place"))
    named = [
        images[entry.image_id] for entry in entries if entry.image_id in images
    ]
    before = row.pictures_before or _before(
        next((each for each in images.values() if each.is_main), None)
    )
    wrote = {
        key
        for entry in entries
        if entry.state == CataloguePictureState.THERE
        and entry.image_id in images
        for key in _give_texts(entry, images[entry.image_id])
    }
    going = _going(this, entries, images)
    before["removed"] += [snapshot(images[pk]) for pk in going]
    for pk in sorted(
        going, key=lambda pk: images[pk].sort_order or 0, reverse=True
    ):
        images[pk].delete()
    kept_main = any(
        each.is_main for pk, each in images.items() if pk not in going
    )
    first_came = bool(entries) and entries[0].image_id in images
    main = named[0] if named and (first_came or not kept_main) else None
    if main is not None and not main.is_main:
        main.is_main = True
        main.save(update_fields=["is_main"])
        wrote.add(IMAGES)
    if this.replace_pictures and going:
        for place, image in enumerate(named):
            ProductImage.objects.filter(pk=image.pk).update(sort_order=place)
    if going or any(
        entry.state == CataloguePictureState.ADDED for entry in entries
    ):
        wrote.add(IMAGES)
    row.pictures_before = before
    row.pictures_wait = False
    row.wrote = [*row.wrote, *sorted(wrote.difference(row.wrote))]
    row.save(update_fields=["pictures_before", "pictures_wait", "wrote"])
    return True


def _give_texts(
    entry: CatalogueImportPicture, image: ProductImage
) -> list[str]:
    """Give a picture that was there the texts of the row. Returns the
    columns that changed it."""
    held = alts_of(image)
    new = {
        language: text
        for language, text in entry.alts.items()
        if held.get(language, "") != text
    }
    if not new:
        return []
    entry.alts_before = {
        language: held.get(language, "") for language in new
    } | entry.alts_before
    entry.save(update_fields=["alts_before"])
    for language, text in new.items():
        image.set_current_language(language)
        image.alt_text = text
    image.save()
    return [f"image_alt_{language}" for language in new]


def _going(
    this: CatalogueImport,
    entries: Sequence[CatalogueImportPicture],
    images: dict[int, ProductImage],
) -> set[int]:
    """The pictures of the product that the row's take the place of: with
    "replace" all others, once every one of the row's is there; and one
    fetched again that was changed at its source."""
    ours = {entry.image_id for entry in entries}
    addresses = {
        entry.address for entry in entries if entry.image_id is not None
    }
    going = {
        pk
        for pk, image in images.items()
        if pk not in ours and image.source_url and image.source_url in addresses
    }
    if this.replace_pictures and None not in ours:
        going |= images.keys() - ours
    return going


# -- counted, and tried again -----------------------------------------------


def _count(this: CatalogueImport) -> None:
    counted = Counter(this.pictures.values_list("state", flat=True))
    this.pictures_added = counted[CataloguePictureState.ADDED]
    this.pictures_failed = counted[CataloguePictureState.FAILED]
    this.save(update_fields=["pictures_added", "pictures_failed"])


def count(this: CatalogueImport) -> None:
    """Count what became of the pictures, once the import ends."""
    if this.pictures_total:
        _count(this)


def leave_those_of_failed_rows(this: CatalogueImport) -> None:
    """A row that was not applied has no pictures."""
    failed = this.rows.filter(
        pictures_wait=True, state=CatalogueRowState.FAILED
    )
    this.pictures.filter(
        row__in=failed, state=CataloguePictureState.WAITING
    ).update(
        state=CataloguePictureState.FAILED,
        why=gettext("Its row could not be applied."),
    )
    failed.update(pictures_wait=False)


def try_again(this: CatalogueImport) -> None:
    """Let the pictures that failed, and those a stop left, be fetched."""
    left = this.pictures.all().left()
    CatalogueImportRow.objects.filter(pictures__in=left).update(
        pictures_wait=True
    )
    this.pictures.filter(pk__in=left.values("pk")).update(
        state=CataloguePictureState.WAITING, tries=0, why=""
    )
