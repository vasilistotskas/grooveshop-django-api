"""The life of an import: uploaded, checked, looked at, applied, deleted.

A check writes what each row would do, and the names the file needs that the
store does not have, and touches nothing else. Only ``start_applying``, which a
person asks for on the page that shows it, moves the import on. The names are
then made (``product.catalogue.making``) and the rows applied, in chunks, each
task queueing the next, one short transaction for each: what is done is on
them, so a worker that dies, a message delivered twice or a deploy in the
middle goes on at the first that is not.

The undo of an import has the same life: ``product.catalogue.undoing`` says
what its rows are, which come from the import's and not from a file.
"""

from __future__ import annotations

import hashlib
import logging
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from django import db
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files import File
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Count, Q
from django.utils import timezone, translation
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from psycopg.errors import ForeignKeyViolation

from builder.uses import DocumentUses, DraftsUnread
from core.db.locks import (
    LockTaken,
    LockWaitRanOut,
    held_across_calls,
    held_if_free,
)
from core.memory import at_most_more
from meili.batching import collect_reindex
from product.catalogue import (
    checking,
    fetching,
    given_back,
    locks,
    making,
    reading,
    related,
    sources,
    undoing,
)
from product.catalogue.cells import CellError
from product.catalogue.changes import (
    ProductGone,
    create_product,
    save_changes,
)
from product.catalogue.checked import Checked, Problem
from product.catalogue.notices import (
    notices_of,
    notices_of_pictures,
    other_store,
    refuse_useless,
)
from product.catalogue.pictures import KEYS as PICTURES
from product.catalogue.pictures import Pictures
from product.catalogue.reading import FileRefused, Line
from product.catalogue.relations import Known
from product.catalogue.settling import count_checked, settle
from product.catalogue.undoing_names import take_names
from product.enum.catalogue import (
    CatalogueJobError,
    CatalogueJobKind,
    CatalogueJobStatus,
    CatalogueNameKind,
    CataloguePictureState,
    CatalogueRowAction,
    CatalogueRowState,
)
from product.models.attribute import Attribute
from product.models.attribute_value import AttributeValue
from product.models.brand import Brand
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportPicture,
    CatalogueImportRow,
    catalogue_report_name,
)
from product.models.catalogue_job import CatalogueJob, catalogue_file_name
from product.models.category import ProductCategory
from tag.models.tag import Tag
from vat.models import Vat
lazy from product import signals as product_signals

logger = logging.getLogger(__name__)

#: How long the file, its report and its rows are kept.
KEPT_FOR = timedelta(days=7)

CHECK_CHUNK = 500
CHECK_LETTERS = 2_000_000
APPLY_CHUNK = 200

#: One file is checked at a time, whichever store's it is. Two at their
#: ceiling are more than a worker's pod has, and it runs four tasks at once.
CHECK_TURN = "catalogue-check"
#: A file that has to wait asks again after this long.
TURN_AGAIN_AFTER = timedelta(seconds=15)

#: Work not touched for this long lost its task: every chunk touches it.
STALLED_AFTER = timedelta(minutes=5)
#: Times a stalled import is queued again before it is given up on.
MAX_RESUMES = 5


#: As many names as fill about half of what an import may take: 240,000 tags
#: took 1,097 MB.
MANY_NAMES = 40_000

REST = _(
    "It needs more memory than an import may take. Import what is left in "
    "parts."
)


class NotNow(Exception):
    """What was asked cannot be done to the import as it is, and why."""

    def __init__(self, why: StrOrPromise) -> None:
        super().__init__(why)
        self.why = why


NOTHING_TO_UNDO = _("This import can no longer be undone.")


class NotItsTurn(Exception):
    """Another store has the turn, or gets it now: go on after a while."""

    def __init__(self, again_after: timedelta) -> None:
        super().__init__(again_after)
        self.again_after = again_after


BUSY = _(
    "Another import is being checked or applied. Try again when it has ended."
)


# -- upload ---------------------------------------------------------------


def request_import(
    user: Any,
    upload: File,
    *,
    may_set_cost: bool,
    language: str,
    publish_new: bool,
    create_names: bool,
    create_structure: bool,
    replace_pictures: bool,
    refetch_pictures: bool,
) -> CatalogueJob:
    """A new import of *upload* for the staff member *user*, whose check the
    caller queues. *create_names* allows new brands, tags and attribute
    values, *create_structure* new categories and attributes, and
    *publish_new* shows what is new in the store at once. *replace_pictures*
    puts the pictures of a row in the place of those its product has, and
    *refetch_pictures* fetches also those it has already. Raises
    ``FileRefused`` and ``NotNow``."""
    upload.seek(0)
    file_format = reading.file_format(upload.read(8))
    upload.seek(0)
    job = CatalogueJob(
        kind=CatalogueJobKind.IMPORT,
        file_format=file_format,
        language=language,
        # Until the file is read: whether it may hold them.
        with_cost_price=may_set_cost,
        requested_by=user,
        sha256=hashlib.file_digest(upload, "sha256").hexdigest(),
        file_size=upload.size,
        expires_at=timezone.now() + KEPT_FOR,
    )
    upload.seek(0)
    try:
        with transaction.atomic():
            job.save()
            CatalogueImport.objects.create(
                job=job,
                publish_new=publish_new,
                create_names=create_names,
                create_structure=create_structure,
                replace_pictures=replace_pictures,
                refetch_pictures=refetch_pictures,
            )
            job.file.save(upload.name or "catalogue", upload)
    except IntegrityError as error:
        raise NotNow(BUSY) from error
    except BaseException:
        job.file.storage.delete(catalogue_file_name(job))
        raise
    return job


@transaction.atomic
def request_undo(job_id: int, user: Any, *, language: str) -> CatalogueJob:
    """The undo of the import *job_id* for the staff member *user*, whose
    check the caller queues. Raises ``NotNow``."""
    # Its rows stay until the lock goes: ``purge`` waits for it.
    source = CatalogueImport.objects.select_for_update().get(job=job_id)
    if not source.can_be_undone:
        raise NotNow(NOTHING_TO_UNDO)
    job = CatalogueJob.objects.create(
        kind=CatalogueJobKind.UNDO,
        language=language,
        with_cost_price=source.job.with_cost_price,
        requested_by=user,
        # As long as the rows it is made of.
        expires_at=source.job.expires_at,
    )
    try:
        with transaction.atomic():
            CatalogueImport.objects.create(job=job, undoes=source)
    except IntegrityError as error:
        raise NotNow(BUSY) from error
    return job


# -- check ----------------------------------------------------------------


def _touch(job_id: int, was: CatalogueJobStatus, **changes: Any) -> bool:
    """Set *changes* on a job that still has the status *was*, and that it
    moved."""
    moved = bool(
        CatalogueJob.objects.filter(pk=job_id, status=was).update(
            updated_at=timezone.now(), **changes
        )
    )
    if moved:
        CatalogueImport.objects.filter(job=job_id).update(resumed=0)
    return moved


def check(job_id: int) -> bool:
    """Read the file of an import, or the import that an undo takes back, and
    write what each row would do. Returns
    whether this call did it: another copy of the task may be at it, or be
    done. A file that cannot be imported ends the job with the reason. Raises
    ``NotItsTurn``, the job waiting, while another file is checked: the lock
    is the session's, so it is free again when the holder's worker dies, and
    the task's time limit is the longest it is held."""
    try:
        # Its own lock first: a job that has it and not the turn is at rest.
        with held_across_calls(
            f"catalogue-check:{db.connection.schema_name}:{job_id}"
        ):
            if CatalogueImport.objects.filter(
                job=job_id, undoes__isnull=False
            ).exists():
                # It reads no file.
                return _check(job_id)
            try:
                with held_if_free(CHECK_TURN):
                    return _check(job_id)
            except LockTaken:
                if _wait(job_id):
                    raise NotItsTurn(TURN_AGAIN_AFTER) from None
                return False
    except LockWaitRanOut:
        return False


def _wait(job_id: int) -> bool:
    """Put a job that is still to be checked back to waiting, and return
    whether it is one. It moved, so ``stalled`` leaves it alone."""
    return any(
        _touch(job_id, was, status=CatalogueJobStatus.PENDING, done=0)
        for was in (CatalogueJobStatus.PENDING, CatalogueJobStatus.RUNNING)
    )


def _check(job_id: int) -> bool:
    started = CatalogueJob.objects.filter(
        pk=job_id,
        kind__in=(CatalogueJobKind.IMPORT, CatalogueJobKind.UNDO),
        status__in=(CatalogueJobStatus.PENDING, CatalogueJobStatus.RUNNING),
    ).update(
        status=CatalogueJobStatus.RUNNING, done=0, updated_at=timezone.now()
    )
    if not started:
        return False
    this = CatalogueImport.objects.select_related("job").get(job=job_id)
    # What a copy that died left behind.
    this.rows.all().delete()
    this.names.all().delete()
    with translation.override(this.job.language):
        try:
            with at_most_more(settings.CATALOGUE_IMPORT_MAX_MEMORY_BYTES):
                if this.is_undo:
                    _plan_undo(this)
                else:
                    _read(this)
        except FileRefused as refused:
            end(
                job_id,
                CatalogueJobError.REFUSED,
                refusal=str(refused.why),
            )
        except sources.Asks as asks:
            _ask(this, asks)
        except DraftsUnread:
            end(
                job_id,
                CatalogueJobError.REFUSED,
                refusal=gettext(
                    "The pages of your store could not be checked just now. "
                    "Try again in a few minutes."
                ),
            )
        except MemoryError:
            _end_out_of_memory(
                job_id,
                CatalogueJobError.REFUSED,
                "" if this.is_undo else reading.TOO_LARGE,
            )
    return True


def _end_out_of_memory(
    job_id: int, error: CatalogueJobError, otherwise: StrOrPromise
) -> None:
    """End an import that met its ceiling and say why, to who uploaded it: a
    store with many names fills it whatever the file, else *otherwise*."""
    logger.warning(
        "Catalogue import %s was ended: it needs too much memory", job_id
    )
    names = sum(
        model.objects.count()
        for model in (ProductCategory, Brand, Tag, Attribute, AttributeValue)
    )
    language = CatalogueJob.objects.values_list("language", flat=True).get(
        pk=job_id
    )
    with translation.override(language):
        end(
            job_id,
            error,
            refusal=str(
                _(
                    "Your store has too many names for an import: %(count)d "
                    "categories, brands, tags, attributes and values. Delete "
                    "those that no product uses."
                )
                % {"count": names}
                if names > MANY_NAMES
                else otherwise
            ),
        )


def _chunks(rows: Iterable[Line]) -> Iterator[list[Line]]:
    """*rows*, ``CHECK_CHUNK`` at a time, or fewer when their texts are long:
    what is checked and written together is held together."""
    chunk: list[Line] = []
    letters = 0
    for line in rows:
        chunk.append(line)
        letters += sum(
            len(cell) for cell in line.cells if isinstance(cell, str)
        )
        if len(chunk) == CHECK_CHUNK or letters > CHECK_LETTERS:
            yield chunk
            chunk, letters = [], 0
    if chunk:
        yield chunk


def _read(this: CatalogueImport) -> None:
    job = this.job
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "catalogue"
        with job.file.open("rb") as stored:
            path.write_bytes(stored.read())
        with sources.opened(this, path) as table:
            with_cost = checking.COST in table.keys
            refuse_useless(table)
            notices = notices_of(this, table)
            keys = [
                "" if key == checking.COST and not job.with_cost_price else key
                for key in table.keys
            ]
            checker = checking.Checker(
                keys,
                rates={vat.value: vat for vat in Vat.objects.order_by("-pk")},
                may_create=_may_create(this),
                publish_new=this.publish_new,
                from_another_store=other_store(table) is not None,
                pictures=Pictures(
                    replace=this.replace_pictures,
                    refetch=this.refetch_pictures,
                ),
                only_fills=table.only_fills,
                called=table.called,
            )
            total = 0
            for lines in _chunks(table.rows):
                _write_rows(this, checker.check(lines))
                total += len(lines)
                _touch(job.pk, CatalogueJobStatus.RUNNING, done=total)
        if not total:
            raise FileRefused(_("The file has no products."))
        most = settings.CATALOGUE_IMPORT_MAX_PICTURES
        if len(checker.pictures.wanted) > most:
            raise FileRefused(
                _(
                    "The file has more than %(limit)d new pictures. Import it "
                    "in parts."
                )
                % {"limit": most}
            )
        settle(this, checker)
        this.called = dict(table.called)
        notices += notices_of_pictures(this)
        this.notices = notices
        this.rows_total = total
        count_checked(this)
        if this.with_errors:
            _touch(job.pk, CatalogueJobStatus.RUNNING)
            report = Path(folder) / "report.xlsx"
            given_back.write_errors(this, sources.opened(this, path), report)
            this.report.storage.delete(catalogue_report_name(this))
            with report.open("rb") as file:
                this.report.save(report.name, File(file), save=False)
    _to_review(this, with_cost_price=job.with_cost_price and with_cost)


@transaction.atomic
def _ask(this: CatalogueImport, asks: sources.Asks) -> None:
    """Leave the check until who uploaded the file has said what it does not
    say."""
    this.source, this.questions = asks.source, asks.questions
    this.is_busy = False
    this.save(update_fields=["source", "questions", "is_busy"])
    _touch(
        this.job_id,
        CatalogueJobStatus.RUNNING,
        status=CatalogueJobStatus.ASKING,
        done=0,
    )


@transaction.atomic
def answer(
    job_id: int, answers: Mapping[str, Any], *, create_structure: bool
) -> None:
    """Let the check go on with *answers*, those of ``adapted.Answers``; the
    caller queues it. Raises ``NotNow``."""
    # ``purge`` waits for the lock, and leaves one that is busy.
    this = CatalogueImport.objects.select_for_update().get(job=job_id)
    if this.job.status != CatalogueJobStatus.ASKING or not this.job.file:
        raise NotNow(_("This import does not wait for answers."))
    this.answers = dict(answers)
    this.create_structure = create_structure
    this.is_busy, this.resumed = True, 0
    try:
        with transaction.atomic():
            this.save(
                update_fields=[
                    "answers",
                    "create_structure",
                    "is_busy",
                    "resumed",
                ]
            )
    except IntegrityError as error:
        raise NotNow(BUSY) from error
    _touch(job_id, CatalogueJobStatus.ASKING, status=CatalogueJobStatus.PENDING)


@transaction.atomic
def _to_review(this: CatalogueImport, **changes: Any) -> None:
    this.is_busy = False
    this.save()
    _touch(
        this.job_id,
        CatalogueJobStatus.RUNNING,
        status=CatalogueJobStatus.REVIEW,
        **changes,
    )


def _plan_undo(this: CatalogueImport) -> None:
    for total in undoing.plan(this):
        this.rows_total = total
        _touch(this.job_id, CatalogueJobStatus.RUNNING, done=total)
    count_checked(this)
    _to_review(this)


def _may_create(this: CatalogueImport) -> frozenset[CatalogueNameKind]:
    allowed: frozenset[CatalogueNameKind] = frozenset()
    if this.create_names:
        allowed |= related.NAMES_OF_PRODUCTS
    if this.create_structure:
        allowed |= related.STRUCTURE
    return allowed


def _write_rows(this: CatalogueImport, checked: Sequence[Checked]) -> None:
    rows = CatalogueImportRow.objects.bulk_create(
        CatalogueImportRow(
            catalogue_import=this,
            number=row.number,
            code=row.code[:255],
            product_id=row.product_id,
            action=row.action,
            changes=row.changes,
            beside=row.beside,
            problems=[problem.as_json() for problem in row.problems],
            may_alert=row.alerts,
            sets_stock=row.sets_stock,
            with_vat=row.with_vat,
            by_number=row.by_number or None,
            pictures_wait=bool(row.pictures),
            pictures_seen=row.pictures_seen,
        )
        for row in checked
    )
    CatalogueImportPicture.objects.bulk_create(
        CatalogueImportPicture(
            catalogue_import=this,
            row=row,
            place=place,
            address=picture.address,
            site=picture.site,
            alts=picture.alts,
            image_id=picture.image_id,
            why=picture.why,
            state=CataloguePictureState.FAILED
            if picture.why
            else CataloguePictureState.WAITING
            if picture.image_id is None
            else CataloguePictureState.THERE,
        )
        for row, each in zip(rows, checked, strict=True)
        for place, picture in enumerate(each.pictures, start=1)
    )


# -- apply ----------------------------------------------------------------


@transaction.atomic
def start_applying(
    job_id: int, user: Any, *, skip_errors: bool, may_set_cost: bool
) -> None:
    """Let the changes that were shown be made, by *user*; the caller queues
    the first chunk. Raises ``NotNow``."""
    # The job is read once the lock is held: ``purge`` may have had it.
    this = CatalogueImport.objects.select_for_update().get(job=job_id)
    if this.job.status != CatalogueJobStatus.REVIEW:
        raise NotNow(_("This import is not waiting to be applied."))
    if this.is_undo:
        # Locked, so that ``purge`` leaves its rows until the undo is over.
        source = CatalogueImport.objects.select_for_update().get(
            pk=this.undoes_id
        )
        if not source.can_give_back:
            raise NotNow(NOTHING_TO_UNDO)
    elif not this.job.file:
        raise NotNow(_("The file of this import was deleted."))
    if this.job.with_cost_price and not may_set_cost:
        raise NotNow(
            _("This import changes cost prices, so only an owner can apply it.")
        )
    if this.with_errors and not skip_errors:
        raise NotNow(
            _("Some rows have errors. Correct them, or choose to skip them.")
        )
    if not this.to_apply and not this.names.all().waiting().exists():
        raise NotNow(_("There is nothing to change."))
    this.is_busy = True
    this.resumed = 0
    this.applied_by = user
    this.applied_at = timezone.now()
    try:
        with transaction.atomic():
            this.save(
                update_fields=[
                    "is_busy",
                    "resumed",
                    "applied_by_id",
                    "applied_at",
                ]
            )
    except IntegrityError as error:
        raise NotNow(BUSY) from error
    _touch(
        this.job_id,
        CatalogueJobStatus.REVIEW,
        status=CatalogueJobStatus.APPLYING,
        done=0,
        # The values from before are in the rows: a week to put them back.
        expires_at=timezone.now() + KEPT_FOR,
    )


def _apply_key(job_id: int) -> str:
    """The lock of the one copy of the task that applies an import."""
    return f"catalogue-apply:{db.connection.schema_name}:{job_id}"


def apply_chunk(job_id: int) -> bool:
    """Make the next names the rows need or, with all of them made, apply the
    next rows. Returns whether there may be more for this call to queue. One
    copy of the task at a time: what the job counts as done is queued for the
    search, and another copy cannot tell what this one still holds. Ends an
    import that needs more memory than one may take: it reads every name the
    store has.

    Then the pictures. Raises ``NotItsTurn`` after each chunk of them, or when
    another store has the turn: the task comes back."""
    try:
        with held_across_calls(_apply_key(job_id)):
            this = _with_pictures_next(job_id)
            if this is not None:
                return _pictures_chunk(this)
            try:
                with at_most_more(settings.CATALOGUE_IMPORT_MAX_MEMORY_BYTES):
                    return _apply_chunk(job_id)
            except MemoryError:
                _end_out_of_memory(job_id, CatalogueJobError.UNEXPECTED, REST)
                return False
    except LockWaitRanOut:
        return False


def _with_pictures_next(job_id: int) -> CatalogueImport | None:
    """The import, once only its pictures are left to do."""
    this = (
        CatalogueImport.objects.select_related("job")
        .filter(job=job_id, job__status=CatalogueJobStatus.APPLYING)
        .first()
    )
    if (
        this is None
        or this.is_undo
        or this.names.all().waiting().exists()
        or this.rows.all().waiting().exists()
        or not fetching.pending(this)
    ):
        return None
    return this


def _pictures_chunk(this: CatalogueImport) -> bool:
    if _index_what_was_cut(this):
        _count_applied(this)
        _touch(this.job_id, CatalogueJobStatus.APPLYING, done=this.gone_over)
    try:
        with (
            held_if_free(fetching.TURN),
            translation.override(this.job.language),
        ):
            if not fetching.go_on(this):
                return False
    except LockTaken:
        locks.touch(this)
        raise NotItsTurn(fetching.TURN_AGAIN_AFTER) from None
    if fetching.pending(this):
        locks.touch(this)
        raise NotItsTurn(fetching.again_after(this))
    _finish(this, CatalogueJobStatus.DONE)
    return False


def _apply_chunk(job_id: int) -> bool:
    this = (
        CatalogueImport.objects.select_related("job")
        .filter(job=job_id, job__status=CatalogueJobStatus.APPLYING)
        .first()
    )
    if this is None:
        return False
    if _index_what_was_cut(this):
        # It moved, though not to the end of a chunk.
        _count_applied(this)
        _touch(job_id, CatalogueJobStatus.APPLYING, done=this.gone_over)
    with collect_reindex(), translation.override(this.job.language):
        if not this.is_undo and making.make_names(this):
            return _touch(job_id, CatalogueJobStatus.APPLYING, done=0)
        known = Known(new_groups=making.new_groups(this.undoes or this))
        pages = undoing.pages_of(this) if this.is_undo else None
        ids = list(
            this.rows.all().waiting().values_list("pk", flat=True)[:APPLY_CHUNK]
        )
        for row_id in ids:
            if not _apply_row(this, row_id, known, pages):
                return False
        if pages is not None and not ids:
            # A name goes once no row needs it any more.
            take_names(this, pages)
    _count_applied(this)
    if this.rows.all().waiting().exists() or (
        this.is_undo and this.names.all().waiting().exists()
    ):
        return _touch(job_id, CatalogueJobStatus.APPLYING, done=this.gone_over)
    with translation.override(this.job.language):
        fetching.leave_those_of_failed_rows(this)
    if not this.is_undo and fetching.pending(this):
        return _touch(job_id, CatalogueJobStatus.APPLYING, done=this.gone_over)
    _finish(this, CatalogueJobStatus.DONE)
    return False


def _index_what_was_cut(this: CatalogueImport) -> bool:
    """Queue for the search the products of a chunk whose worker died before
    it did: the rows gone over since the job last counted them. Returns
    whether there were any."""
    ids = list(
        this.rows.all()
        .gone_over()
        .values_list("product_id", flat=True)[this.job.done :]
    )
    if ids:
        product_signals.reindex_products_by_pk(ids)
    return bool(ids)


def _apply_row(
    this: CatalogueImport,
    row_id: int,
    known: Known,
    pages: DocumentUses | None,
) -> bool:
    """Make the product or the changes of one row and say so on it, in one
    transaction. Returns ``False``, nothing done, when the import has
    ended."""
    failed: StrOrPromise
    try:
        with transaction.atomic():
            if not locks.goes_on(this):
                return False
            row = (
                CatalogueImportRow.objects.all()
                .waiting()
                .select_for_update()
                .filter(pk=row_id)
                .first()
            )
            if row is None:
                # Another copy of the task was here.
                return True
            locks.limit_waits()
            if pages is not None:
                row.state = undoing.take_back(this, row, known, pages)
            else:
                row.state = _write_row(this, row, known)
            row.save(
                update_fields=[
                    "state",
                    "wrote",
                    "wrote_by_number",
                    "left",
                    "problems",
                    "product_id",
                ]
            )
            return True
    except CellError as error:
        failed = error.why
    except ProductGone:
        failed = _("The product was deleted after the check.")
    except ValidationError as error:
        failed = " ".join(error.messages)
    except IntegrityError as error:
        failed = (
            _("Something this row names was deleted a moment ago.")
            if isinstance(error.__cause__, ForeignKeyViolation)
            else _("Another product has this SKU, reference or address now.")
        )
    except OperationalError as error:
        if not locks.waited_too_long(error):
            raise
        failed = _("Something else was changing the product.")
    except locks.NOT_ABOUT_ONE:
        raise
    except Exception:
        logger.exception(
            "Row %s of catalogue import %s could not be applied",
            row_id,
            this.job_id,
        )
        failed = _("Something went wrong with this product.")
    return _fail_row(this, row_id, str(failed))


def _write_row(
    this: CatalogueImport, row: CatalogueImportRow, known: Known
) -> CatalogueRowState:
    """Make the product or the changes of a row of a file, and return what
    became of it."""
    reason = undoing.import_reason(this.job_id)
    # The pictures follow once every row is applied (``fetching``).
    changes = {
        key: change
        for key, change in row.changes.items()
        if key not in PICTURES
    }
    if row.product_id is None:
        row.product_id = create_product(
            {key: after for key, (_none, after) in changes.items()},
            staff_id=this.applied_by_id,
            reason=reason,
            known=known,
        ).pk
        return CatalogueRowState.APPLIED
    row.wrote, row.left, row.wrote_by_number = save_changes(
        row.product_id,
        changes,
        beside=row.beside,
        staff_id=this.applied_by_id,
        reason=reason,
        known=known,
    )
    row.problems += [
        Problem(
            key,
            gettext(
                "Someone changed this after the check, so it was left as it is."
            ),
            blocks=False,
        ).as_json()
        for key in row.left
    ]
    return CatalogueRowState.PARTLY if row.left else CatalogueRowState.APPLIED


@transaction.atomic
def _fail_row(this: CatalogueImport, row_id: int, why: str) -> bool:
    """Say on a row why it failed. Returns ``False``, nothing said, when the
    import has ended since: its rows are counted, and this one was not
    applied."""
    if not locks.goes_on(this):
        return False
    row = (
        CatalogueImportRow.objects.all()
        .waiting()
        .select_for_update()
        .filter(pk=row_id)
        .first()
    )
    if row is not None:
        row.state = CatalogueRowState.FAILED
        row.problems.append(Problem("", why, blocks=True).as_json())
        row.save(update_fields=["state", "problems"])
    return True


def _count_applied(this: CatalogueImport) -> None:
    new = Q(action=CatalogueRowAction.CREATE)
    counts = this.rows.aggregate(
        created=Count("pk", filter=new & Q(state=CatalogueRowState.APPLIED)),
        applied=Count(
            "pk",
            filter=Q(
                action=CatalogueRowAction.UPDATE,
                state=CatalogueRowState.APPLIED,
            ),
        ),
        partly=Count("pk", filter=Q(state=CatalogueRowState.PARTLY)),
        deleted=Count(
            "pk",
            filter=Q(
                action=CatalogueRowAction.DELETE,
                state=CatalogueRowState.APPLIED,
            ),
        ),
        failed=Count("pk", filter=Q(state=CatalogueRowState.FAILED)),
    )
    for name, count in counts.items():
        setattr(this, name, count)
    this.save(update_fields=list(counts))
    fetching.count(this)


@transaction.atomic
def _finish(this: CatalogueImport, status: CatalogueJobStatus) -> bool:
    # First: it waits for the row being written, and none follows.
    if not _touch(this.job_id, CatalogueJobStatus.APPLYING, status=status):
        return False
    _count_applied(this)
    CatalogueJob.objects.filter(pk=this.job_id).update(done=this.gone_over)
    CatalogueImport.objects.filter(pk=this.pk).update(is_busy=False)
    return True


@transaction.atomic
def go_on_with_pictures(job_id: int) -> None:
    """Let the pictures that failed, or that a stop left, be fetched; the
    caller queues the first chunk. Raises ``NotNow``, also while the task that
    was stopped still deals with what it had fetched: that would count as a
    try of the new round."""
    this = CatalogueImport.objects.select_for_update().get(job=job_id)
    if not this.can_go_on_with_pictures:
        raise NotNow(_("There are no pictures to try again."))
    try:
        # Until this transaction ends.
        with held_if_free(_apply_key(job_id)), transaction.atomic():
            CatalogueImport.objects.filter(pk=this.pk).update(
                is_busy=True, resumed=0
            )
    except LockTaken as error:
        raise NotNow(
            _("The import is still ending. Try again in a moment.")
        ) from error
    except IntegrityError as error:
        raise NotNow(BUSY) from error
    # What an undo showed before does not have the pictures that come now.
    CatalogueJob.objects.filter(
        catalogue_import__undoes=this, status=CatalogueJobStatus.REVIEW
    ).update(status=CatalogueJobStatus.STOPPED)
    fetching.try_again(this)
    CatalogueJob.objects.filter(pk=job_id).update(
        status=CatalogueJobStatus.APPLYING,
        error_code="",
        updated_at=timezone.now(),
    )


def stop(job_id: int) -> None:
    """End an import after the product it is at; what was applied stays.
    Raises ``NotNow``."""
    this = CatalogueImport.objects.select_related("job").get(job=job_id)
    if not _finish(this, CatalogueJobStatus.STOPPED):
        raise NotNow(_("This import is not being applied."))
    _index_what_was_cut(this)


@transaction.atomic
def end(job_id: int, error: CatalogueJobError, *, refusal: str = "") -> None:
    """End an import that is at work as FAILED. What was applied stays."""
    failed = CatalogueJob.objects.filter(
        pk=job_id,
        status__in=(
            CatalogueJobStatus.PENDING,
            CatalogueJobStatus.RUNNING,
            CatalogueJobStatus.APPLYING,
        ),
    ).update(
        status=CatalogueJobStatus.FAILED,
        error_code=error,
        updated_at=timezone.now(),
    )
    if failed:
        this = CatalogueImport.objects.select_related("job").get(job=job_id)
        _index_what_was_cut(this)
        _count_applied(this)
        CatalogueImport.objects.filter(pk=this.pk).update(
            is_busy=False, refusal=refusal
        )


# -- sweeps ---------------------------------------------------------------


def stalled() -> list[tuple[int, CatalogueJobStatus]]:
    """The imports whose task is lost (a worker that died, a message an older
    release did not know), to queue again. One that never moves is ended."""
    found = []
    for this in CatalogueImport.objects.select_related("job").filter(
        is_busy=True, job__updated_at__lt=timezone.now() - STALLED_AFTER
    ):
        if this.resumed >= MAX_RESUMES:
            end(this.job_id, CatalogueJobError.TIMED_OUT)
            continue
        this.resumed += 1
        this.save(update_fields=["resumed"])
        CatalogueJob.objects.filter(pk=this.job_id).update(
            updated_at=timezone.now()
        )
        found.append((this.job_id, CatalogueJobStatus(this.job.status)))
    return found
