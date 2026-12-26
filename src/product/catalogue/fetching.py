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
import traceback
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
from django.db.models import Count, F, Min, Q
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core.memory import at_most_more
from core.net.safe_fetch import (
    FetchBusyError,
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
from core.utils.disk import free_percent
from core.utils.files import sanitize_filename
from product.catalogue import locks
from product.catalogue.arranging import Arrangement, before_of
from product.catalogue.changes import ProductGone, locked
from product.catalogue.pauses import Sites
from product.catalogue.pictures import (
    IMAGES,
    REFUSED,
    own_file,
)
from product.enum.catalogue import CataloguePictureState, CatalogueRowState
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportPicture,
    CatalogueImportPictureQuerySet,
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
#: How often a picture is begun.
MAX_TRIES = 2
#: How often its site may say that it is busy when it is asked for.
MAX_BUSY = 3

NO_PICTURE = _("There is no picture at this address.")
NOT_THERE = _("The address did not answer. Try again later.")
TOO_SLOW = _("The address took too long to answer.")
AROUND = _("The address leads from one to another without an end.")
GONE = _("The product was deleted.")
NO_ROOM = _(
    "One import downloads at most %(limit)d MB of pictures. Import the rest "
    "with another file."
)
WRONG = _("Something went wrong with this picture.")
SILENT = _(
    "Its site does not answer, or wants fewer requests. Try the missing "
    "pictures again later."
)
NO_SPACE = _(
    "There is no room for more pictures now. Try the missing pictures again "
    "later."
)


@dataclass(frozen=True)
class _Kept:
    """A picture as it is to be stored."""

    sha256: str
    #: The upload this store has already, or else the new file.
    name: str = ""
    file: ContentFile | None = None
    #: What the new file is called.
    file_name: str = ""


def pending(this: CatalogueImport) -> bool:
    """Whether a row that was applied still has pictures to do."""
    return this.rows.all().not_arranged().exists()


def go_on(this: CatalogueImport) -> bool:
    """Deal with the next pictures of an import, for about
    ``CHUNK_SECONDS``. Returns ``False``, nothing more done, when the import
    has ended."""
    until = time.monotonic() + CHUNK_SECONDS
    sites = Sites(this)
    with ThreadPoolExecutor(
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE
    ) as downloads:
        while time.monotonic() < until:
            if not _arrange_those_ready(this):
                return False
            _give_up(this, sites)
            batch = _next(this, sites)
            if not batch:
                break
            for picture, found in _found(this, downloads, batch, sites):
                if not _deal_with(this, picture, found):
                    return False
                if time.monotonic() >= until:
                    # What else came is asked for again.
                    break
            _count(this)
            if not locks.touch(this):
                return False
    return _arrange_those_ready(this)


def again_after(this: CatalogueImport) -> timedelta:
    """When an import that still has pictures to do goes on: at once, but for
    the turn it leaves to others, unless every site it needs has a pause."""
    needed = set(
        this.pictures.all().waiting().order_by().values_list("site", flat=True)
    )
    sites = Sites(this)
    if not needed or needed - set(sites.resting):
        return PAUSE
    return max(PAUSE, sites.rested_after(needed))


def _fail_all(pictures: CatalogueImportPictureQuerySet, why: str) -> None:
    CatalogueImportPicture.objects.filter(pk__in=pictures.values("pk")).update(
        state=CataloguePictureState.FAILED, why=why
    )


def _give_up(this: CatalogueImport, sites: Sites) -> None:
    """Leave the pictures of which nothing can come: those that were begun
    ``MAX_TRIES`` times, each of which ended the work, those of a site that
    does not answer, and all new files on a volume that is nearly full."""
    waiting = this.pictures.all().waiting()
    ended = waiting.filter(tries__gte=MAX_TRIES).order_by().values("address")
    _fail_all(waiting.filter(address__in=ended), str(WRONG))
    if sites.given_up:
        _fail_all(waiting.filter(site__in=sites.given_up), str(SILENT))
    # One that is a file of the store takes no more room.
    new = waiting.exclude(site="")
    if not _has_space() and new.exists():
        logger.error(
            "Catalogue import %s stores no more pictures: under %s%% of the "
            "media volume is free",
            this.job_id,
            settings.CATALOGUE_IMPORT_MIN_FREE_PERCENT,
        )
        _fail_all(new, str(NO_SPACE))


def _has_space() -> bool:
    return (
        free_percent(settings.MEDIA_ROOT)
        >= settings.CATALOGUE_IMPORT_MIN_FREE_PERCENT
    )


def _next(this: CatalogueImport, sites: Sites) -> list[CatalogueImportPicture]:
    """The next pictures to fetch at once, few of them from one site and none
    from one that has a pause."""
    batch: list[CatalogueImportPicture] = []
    of_site: Counter[str] = Counter()
    addresses: set[str] = set()
    for picture in (
        this.pictures.all()
        .waiting()
        .exclude(site__in=sites.resting)
        .select_related("row")[:LOOKED_THROUGH]
    ):
        if picture.address in addresses:
            # It has the file of the first, once that is stored.
            continue
        if (
            not picture.site
            or of_site[picture.site]
            < settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE_OF_SITE
        ):
            of_site[picture.site] += 1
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


class _NoRoom(Exception):
    """The import downloaded all that one may."""


def _found(
    this: CatalogueImport,
    downloads: ThreadPoolExecutor,
    batch: Sequence[CatalogueImportPicture],
    sites: Sites,
) -> list[tuple[CatalogueImportPicture, Any]]:
    """Each picture with what is at its address: the name of a file this
    store has, a response, or the error. The threads touch no database. All
    that was downloaded is counted, whatever becomes of it."""
    most = image_limits().largest_file_bytes
    found: dict[int, Any] = {}
    asked = {}
    fetched = _fetched_already(this, batch)
    for picture in batch:
        name = own_file(picture.address) or fetched.get(picture.address)
        if name is not None:
            found[picture.pk] = name
        elif (
            this.pictures_bytes >= settings.CATALOGUE_IMPORT_MAX_PICTURES_BYTES
        ):
            found[picture.pk] = _NoRoom()
        else:
            asked[picture] = downloads.submit(
                safe_fetch, picture.address, max_bytes=most
            )
    for picture, answer in asked.items():
        error = answer.exception()
        found[picture.pk] = error or answer.result()
        this.pictures_bytes += (
            len(answer.result().content)
            if error is None
            else getattr(error, "received", 0)
        )
        if this.pictures_bytes > settings.CATALOGUE_IMPORT_MAX_PICTURES_BYTES:
            found[picture.pk] = _NoRoom()
        sites.heard(picture.site, error)
    if asked:
        this.save(update_fields=["pictures_bytes"])
        sites.save()
    return [(picture, found[picture.pk]) for picture in batch]


def _why(error: BaseException) -> StrOrPromise:
    """What a person reads of a picture that could not be had."""
    if isinstance(error, _NoRoom):
        return NO_ROOM % {
            "limit": settings.CATALOGUE_IMPORT_MAX_PICTURES_BYTES // 1024**2
        }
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
    if isinstance(found, FetchBusyError):
        # The site's, as far as anyone can tell. A shop can say it of one
        # picture for ever, though, so that one goes behind the others.
        busy = picture.busy + 1
        _waiting_for(this, picture).update(busy=busy)
        return busy < MAX_BUSY or _fail_all_alike(this, picture, str(SILENT))
    # Counted before the work: one that ends the worker, or takes all the
    # time there is, is not the first for ever.
    tries = picture.tries + 1
    begun = _waiting_for(this, picture)
    if isinstance(found, str):
        # The file is there, so the work is this product's own.
        begun = begun.filter(pk=picture.pk)
    begun.update(tries=tries)
    # Each picture has so many tries, so an import that counts one moved.
    CatalogueImport.objects.filter(pk=this.pk).update(resumed=0)
    failed: StrOrPromise
    kept: _Kept | None = None
    try:
        if isinstance(found, BaseException):
            if (
                isinstance(found, ConnectionError | TimeoutError)
                and tries < MAX_TRIES
            ):
                # Once more, after the others.
                return True
            if not isinstance(found, FetchError | _NoRoom):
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
            begun.exclude(pk=picture.pk).update(tries=0)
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
    except Exception as error:
        # Where it was, and not what it says, which can quote the address.
        place = traceback.extract_tb(error.__traceback__)[-1]
        logger.error(
            "Picture %s of catalogue import %s could not be stored: %s at "
            "%s:%s",
            picture.pk,
            this.job_id,
            type(error).__name__,
            place.filename,
            place.lineno,
        )
        failed = WRONG
    if kept is None:
        return _fail_all_alike(this, picture, str(failed))
    return _fail(this, picture, str(failed))


def _waiting_for(
    this: CatalogueImport, picture: CatalogueImportPicture
) -> CatalogueImportPictureQuerySet:
    """The pictures that wait for the file of *picture*, itself too: the
    variations of a product share theirs, and it is asked for as one."""
    return this.pictures.all().waiting().filter(address=picture.address)


@transaction.atomic
def _fail_all_alike(
    this: CatalogueImport, picture: CatalogueImportPicture, why: str
) -> bool:
    if not locks.goes_on(this):
        return False
    _fail_all(_waiting_for(this, picture), why)
    return True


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
    return sanitize_filename(f"{stem or 'picture'}.{extension}")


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
        file=ContentFile(content),
        file_name=_file_name(picture.address, extension),
    )


def _stored_already(name: str) -> _Kept:
    """The upload *name* of this store, which a second row can share."""
    with default_storage.open(name) as file:
        validate_servable_image(file, formats=PRODUCT_IMAGE_FORMATS)
        file.seek(0)
        return _Kept(sha256=hashlib.sha256(file.read()).hexdigest(), name=name)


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
        if kept.file is not None and not _has_space():
            return _fail(this, picture, str(NO_SPACE))
        # At once, for a stop may leave the rest: what an undo needs, and a
        # main picture for a product that has none.
        main = product.images.filter(is_main=True).first()
        if row.pictures_before is None:
            row.pictures_before = before_of(main)
            row.wrote = [*row.wrote, IMAGES]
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
        row.pictures_before["added"][str(image.pk)] = image.image.name
        if main is None:
            row.pictures_before["set_main"] = image.pk
        row.save(update_fields=["pictures_before", "wrote"])
        entry.state, entry.image_id = CataloguePictureState.ADDED, image.pk
    entry.why = ""
    entry.save(update_fields=["state", "image_id", "why"])
    return True


# -- in their places --------------------------------------------------------


def _arrange_those_ready(this: CatalogueImport) -> bool:
    """Arrange the pictures of the rows that wait for no more of them.
    Returns ``False`` when the import has ended."""
    ready = (
        this.rows.all()
        .not_arranged()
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
    arranged = Arrangement(this, row, locked(row.product_id))
    arranged.apply()
    return True


# -- counted, and tried again -----------------------------------------------


def _count(this: CatalogueImport) -> None:
    counted = Counter(
        dict(
            this.pictures.order_by()
            .values_list("state")
            .annotate(pictures=Count("pk"))
        )
    )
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
    """Let the pictures that failed, and those a stop left, be fetched.

    Pictures whose site was busy before stay behind those not yet asked, so a
    run of always-busy pictures does not spend the new round's pauses before
    the good ones are reached. They keep one busy answer, no more, however many
    the last round counted: with all of them this round would give up at the
    first. When every picture left of a site has been busy, none does.
    """
    left = this.pictures.all().left()
    CatalogueImportRow.objects.filter(pictures__in=left).update(
        pictures_wait=True
    )
    for site, least in (
        left.order_by().values_list("site").annotate(least=Min("busy"))
    ):
        if least:
            this.pictures.filter(
                pk__in=left.filter(site=site).values("pk")
            ).update(busy=F("busy") - least)
    this.pictures.filter(pk__in=left.values("pk"), busy__gt=1).update(busy=1)
    this.pictures.filter(pk__in=left.values("pk")).update(
        state=CataloguePictureState.WAITING, tries=0, why=""
    )
    CatalogueImport.objects.filter(pk=this.pk).update(sites={})
