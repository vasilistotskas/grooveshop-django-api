"""The life of an import: uploaded, checked, looked at, applied, deleted.

A check writes what each row would do, and the names the file needs that the
store does not have, and touches nothing else. Only ``start_applying``, which a
person asks for on the page that shows it, moves the import on. The names are
then made (``product.catalogue.making``) and the rows applied, in chunks, each
task queueing the next, one short transaction for each: what is done is on
them, so a worker that dies, a message delivered twice or a deploy in the
middle goes on at the first that is not.
"""

from __future__ import annotations

import hashlib
import logging
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from datetime import timedelta
from itertools import batched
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

from core.db.locks import (
    LockTaken,
    LockWaitRanOut,
    held_across_calls,
    held_if_free,
)
from core.memory import at_most_more
from meili.batching import collect_reindex
from product.catalogue import (
    cells,
    checking,
    given_back,
    groups,
    locks,
    making,
    reading,
    related,
)
from product.catalogue.cells import CellError
from product.catalogue.changes import (
    ProductGone,
    create_product,
    save_changes,
)
from product.catalogue.checked import Checked, Problem
from product.catalogue.files import STORE_ID, STORE_NAME
from product.catalogue.reading import FileRefused, Table
from product.catalogue.relations import GROUP, Known
from product.enum.catalogue import (
    CatalogueJobError,
    CatalogueJobKind,
    CatalogueJobStatus,
    CatalogueNameKind,
    CatalogueNameState,
    CatalogueRowAction,
    CatalogueRowState,
)
from product.models.attribute import Attribute
from product.models.attribute_value import AttributeValue
from product.models.brand import Brand
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportName,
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
#: The same file applied since is worth a word.
SAME_FILE_WITHIN = timedelta(days=7)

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


class NotItsTurn(Exception):
    """Another file is being checked: ask again in ``TURN_AGAIN_AFTER``."""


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
) -> CatalogueJob:
    """A new import of *upload* for the staff member *user*, whose check the
    caller queues. *create_names* allows new brands, tags and attribute
    values, *create_structure* new categories and attributes, and
    *publish_new* shows what is new in the store at once. Raises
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
            )
            job.file.save(upload.name or "catalogue", upload)
    except IntegrityError as error:
        raise NotNow(BUSY) from error
    except BaseException:
        job.file.storage.delete(catalogue_file_name(job))
        raise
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
    """Read the file of an import and write what each row would do. Returns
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
            try:
                with held_if_free(CHECK_TURN):
                    return _check(job_id)
            except LockTaken:
                if _wait(job_id):
                    raise NotItsTurn from None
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
        kind=CatalogueJobKind.IMPORT,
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
                _read(this)
        except FileRefused as refused:
            end(
                job_id,
                CatalogueJobError.REFUSED,
                refusal=str(refused.why),
            )
        except MemoryError:
            _end_out_of_memory(
                job_id, CatalogueJobError.REFUSED, reading.TOO_LARGE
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


def _chunks(
    rows: Iterable[tuple[int, Sequence[Any]]],
) -> Iterator[list[tuple[int, Sequence[Any]]]]:
    """*rows*, ``CHECK_CHUNK`` at a time, or fewer when their texts are long:
    what is checked and written together is held together."""
    chunk: list[tuple[int, Sequence[Any]]] = []
    letters = 0
    for number, row in rows:
        chunk.append((number, row))
        letters += sum(len(cell) for cell in row if isinstance(cell, str))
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
        with reading.opened(path) as table:
            with_cost = checking.COST in table.keys
            _refuse_useless(table)
            notices = _notices(this, table)
            keys = [
                "" if key == checking.COST and not job.with_cost_price else key
                for key in table.keys
            ]
            checker = checking.Checker(
                keys,
                rates={vat.value: vat for vat in Vat.objects.order_by("-pk")},
                may_create=_may_create(this),
                publish_new=this.publish_new,
                from_another_store=_other_store(table) is not None,
            )
            total = 0
            for lines in _chunks(table.rows):
                _write_rows(this, checker.check(lines))
                total += len(lines)
                _touch(job.pk, CatalogueJobStatus.RUNNING, done=total)
        if not total:
            raise FileRefused(_("The file has no products."))
        _settle(this, checker)
        this.notices = notices
        this.rows_total = total
        _count_checked(this)
        if this.with_errors:
            _touch(job.pk, CatalogueJobStatus.RUNNING)
            report = Path(folder) / "report.xlsx"
            given_back.write_errors(this, path, report)
            this.report.storage.delete(catalogue_report_name(this))
            with report.open("rb") as file:
                this.report.save(report.name, File(file), save=False)
    job.with_cost_price = job.with_cost_price and with_cost
    with transaction.atomic():
        this.is_busy = False
        this.save()
        _touch(
            job.pk,
            CatalogueJobStatus.RUNNING,
            status=CatalogueJobStatus.REVIEW,
            with_cost_price=job.with_cost_price,
        )


def _may_create(this: CatalogueImport) -> frozenset[CatalogueNameKind]:
    allowed: frozenset[CatalogueNameKind] = frozenset()
    if this.create_names:
        allowed |= related.NAMES_OF_PRODUCTS
    if this.create_structure:
        allowed |= related.STRUCTURE
    return allowed


def _other_store(table: Table) -> str | None:
    """The name of the store the file is from, when that is not this one."""
    store = table.meta.get(STORE_ID)
    if not store or store == db.connection.schema_name:
        return None
    return str(table.meta.get(STORE_NAME) or store)


def _refuse_useless(table: Table) -> None:
    keys = set(table.keys)
    if not keys.intersection(checking.CODES):
        raise FileRefused(
            _(
                "The first row must name the columns, and one of them must "
                "be sku or external_reference."
            )
        )
    if not keys.intersection(checking.CHANGING):
        raise FileRefused(_("The file has no column that can be imported yet."))


def _notices(this: CatalogueImport, table: Table) -> list[dict[str, Any]]:
    """What there is to know of the file as a whole."""

    def notice(text: str, *, serious: bool = False) -> dict[str, Any]:
        return {"text": text, "serious": serious}

    found = [notice(str(remark)) for remark in table.remarks]
    if (store := _other_store(table)) is not None:
        found.append(
            notice(
                gettext(
                    "This file was exported from another store, %(store)s. A "
                    "code can be a different product there: look at what "
                    "each row would change."
                )
                % {"store": store},
                serious=True,
            )
        )
    same = (
        CatalogueImport.objects.filter(
            job__sha256=this.job.sha256,
            applied_at__gte=timezone.now() - SAME_FILE_WITHIN,
        )
        .order_by("-applied_at")
        .first()
    )
    if same is not None:
        found.append(
            notice(
                gettext("The same file was applied already, as %(import)s.")
                % {"import": same},
                serious=True,
            )
        )
    present = [key for key in table.keys if key and key != reading.PROBLEM]
    if checking.COST in present and not this.job.with_cost_price:
        found.append(
            notice(
                gettext(
                    "The cost prices are not read: only an owner can change "
                    "them."
                )
            )
        )
    later = [key for key in present if key in reading.KEYS - checking.READ]
    if later:
        found.append(
            notice(
                gettext("Not imported yet: %(columns)s.")
                % {"columns": ", ".join(later)}
            )
        )
    unknown = [key for key in present if key not in reading.KEYS]
    if unknown:
        found.append(
            notice(
                gettext("Columns that are not known: %(columns)s.")
                % {"columns": ", ".join(f'"{key}"' for key in unknown)}
            )
        )
    return found


def _as_json(problem: Problem) -> dict[str, Any]:
    return {
        "column": problem.column,
        "text": problem.text,
        "blocks": problem.blocks,
    }


def _write_rows(this: CatalogueImport, checked: Sequence[Checked]) -> None:
    CatalogueImportRow.objects.bulk_create(
        CatalogueImportRow(
            catalogue_import=this,
            number=row.number,
            code=row.code[:255],
            product_id=row.product_id,
            action=row.action,
            changes=row.changes,
            beside=row.beside,
            problems=[_as_json(problem) for problem in row.problems],
            may_alert=row.alerts,
            sets_stock=row.sets_stock,
            with_vat=row.with_vat,
            by_number=row.by_number or None,
        )
        for row in checked
    )


def _settle(this: CatalogueImport, checker: checking.Checker) -> None:
    """Write what only the whole file shows: a product, a new code, an
    address or a reference in two rows, one that another product has, the
    variant groups, and the names to create."""
    settled = checker.related.settle()
    wrong: dict[int, list[Problem]] = {}

    def add(numbers: Sequence[int], column: str, text: str) -> None:
        for number in numbers:
            wrong.setdefault(number, []).append(
                Problem(column, text, blocks=True)
            )

    for numbers in checker.named.values():
        if len(numbers) > 1:
            add(
                numbers,
                "",
                gettext("The same product is in rows %(rows)s.")
                % {"rows": ", ".join(map(str, numbers))},
            )
    for (column, _value), numbers in checker.given.items():
        if len(numbers) > 1:
            add(
                numbers,
                column,
                gettext("Rows %(rows)s have the same value here.")
                % {"rows": ", ".join(map(str, numbers))},
            )
    for column, numbers in checker.alike_but_for_zeros():
        add(
            numbers,
            column,
            gettext(
                "Rows %(rows)s have the same code but for the zeros it starts "
                "with, which a spreadsheet may have changed."
            )
            % {"rows": ", ".join(map(str, numbers))},
        )
    for pair in checking.taken(checker.given):
        add(
            checker.given[pair],
            pair[0],
            gettext("Another product has this already."),
        )
    for numbers, column, text in settled.problems:
        add(numbers, column, text)
    for numbers in batched(
        sorted(wrong.keys() | settled.changes.keys()), CHECK_CHUNK
    ):
        rows = list(this.rows.filter(number__in=numbers))
        for row in rows:
            if row.number in settled.changes:
                before, after = settled.changes[row.number]
                row.changes[GROUP] = [
                    None if row.action == CatalogueRowAction.CREATE else before,
                    after,
                ]
                if row.action == CatalogueRowAction.UNCHANGED:
                    row.action = CatalogueRowAction.UPDATE
            if row.number in wrong:
                row.action = CatalogueRowAction.ERROR
                row.problems += [_as_json(each) for each in wrong[row.number]]
        CatalogueImportRow.objects.bulk_update(
            rows, ["action", "problems", "changes"]
        )
    _write_names(this, checker.related, settled)


def _write_names(
    this: CatalogueImport, of_others: related.Related, settled: groups.Settled
) -> None:
    """Write the names that the rows without errors need, each after what it
    goes under."""
    left_out = set(
        this.rows.filter(action=CatalogueRowAction.ERROR).values_list(
            "number", flat=True
        )
    )

    def used(numbers: Sequence[int]) -> int:
        return len(set(numbers) - left_out)

    near = of_others.close_names()
    names = [
        CatalogueImportName(
            catalogue_import=this,
            kind=kind,
            name=name,
            rows=rows,
            near=near.get((kind, name), ""),
            is_variant=kind == CatalogueNameKind.ATTRIBUTE
            and name in settled.variant_attributes,
        )
        for (kind, name), found in of_others.new_names.items()
        if (rows := used(found.rows))
    ]
    for name, group in settled.groups.items():
        titles = {
            language: [before, after]
            for language, (before, after, rows) in group.titles.items()
            if used(rows)
        }
        rows = used(group.rows) or max(
            (used(rows) for _now, _new, rows in group.titles.values()),
            default=0,
        )
        is_new = isinstance(cells.NAME_OR_NUMBER.read(name), str)
        if used(group.rows) if is_new else titles:
            names.append(
                CatalogueImportName(
                    catalogue_import=this,
                    kind=CatalogueNameKind.GROUP,
                    name=name,
                    rows=rows,
                    titles=titles,
                )
            )
    order = list(CatalogueNameKind)
    # In the file's order within a kind, where a path follows its parents'.
    names.sort(key=lambda each: order.index(CatalogueNameKind(each.kind)))
    CatalogueImportName.objects.bulk_create(names, batch_size=1000)


def _count_checked(this: CatalogueImport) -> None:
    warned = ~Q(problems=[]) & ~Q(action=CatalogueRowAction.ERROR)
    counts = this.rows.aggregate(
        to_create=Count("pk", filter=Q(action=CatalogueRowAction.CREATE)),
        to_update=Count("pk", filter=Q(action=CatalogueRowAction.UPDATE)),
        unchanged=Count("pk", filter=Q(action=CatalogueRowAction.UNCHANGED)),
        with_errors=Count("pk", filter=Q(action=CatalogueRowAction.ERROR)),
        with_warnings=Count("pk", filter=warned),
        may_alert=Count(
            "pk", filter=Q(action=CatalogueRowAction.UPDATE, may_alert=True)
        ),
    )
    for name, count in counts.items():
        setattr(this, name, count)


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
    if not this.job.file:
        raise NotNow(_("The file of this import was deleted."))
    if this.job.with_cost_price and not may_set_cost:
        raise NotNow(
            _("This import changes cost prices, so only an owner can apply it.")
        )
    if this.with_errors and not skip_errors:
        raise NotNow(
            _("Some rows have errors. Correct them, or choose to skip them.")
        )
    if not this.to_apply and not this.names.exists():
        raise NotNow(_("The file changes nothing."))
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


def apply_chunk(job_id: int) -> bool:
    """Make the next names the rows need or, with all of them made, apply the
    next rows. Returns whether there may be more for this call to queue. One
    copy of the task at a time: what the job counts as done is queued for the
    search, and another copy cannot tell what this one still holds. Ends an
    import that needs more memory than one may take: it reads every name the
    store has."""
    try:
        with held_across_calls(
            f"catalogue-apply:{db.connection.schema_name}:{job_id}"
        ):
            try:
                with at_most_more(settings.CATALOGUE_IMPORT_MAX_MEMORY_BYTES):
                    return _apply_chunk(job_id)
            except MemoryError:
                _end_out_of_memory(job_id, CatalogueJobError.UNEXPECTED, REST)
                return False
    except LockWaitRanOut:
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
        if making.make_names(this):
            return _touch(job_id, CatalogueJobStatus.APPLYING, done=0)
        known = Known(new_groups=making.new_groups(this))
        for row_id in list(
            this.rows.all().waiting().values_list("pk", flat=True)[:APPLY_CHUNK]
        ):
            if not _apply_row(this, row_id, known):
                return False
    _count_applied(this)
    if this.rows.all().waiting().exists():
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


def _apply_row(this: CatalogueImport, row_id: int, known: Known) -> bool:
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
            reason = f"catalogue import #{this.job_id}"
            if row.product_id is None:
                row.product_id = create_product(
                    {key: after for key, (_none, after) in row.changes.items()},
                    staff_id=this.applied_by_id,
                    reason=reason,
                    known=known,
                ).pk
            else:
                row.wrote, row.left = save_changes(
                    row.product_id,
                    row.changes,
                    beside=row.beside,
                    staff_id=this.applied_by_id,
                    reason=reason,
                    known=known,
                )
            row.state = (
                CatalogueRowState.PARTLY
                if row.left
                else CatalogueRowState.APPLIED
            )
            row.problems += [
                _as_json(
                    Problem(
                        key,
                        gettext(
                            "Someone changed this after the check, so it was "
                            "left as it is."
                        ),
                        blocks=False,
                    )
                )
                for key in row.left
            ]
            row.save(
                update_fields=[
                    "state",
                    "wrote",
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
        row.problems.append(_as_json(Problem("", why, blocks=True)))
        row.save(update_fields=["state", "problems"])
    return True


def _count_applied(this: CatalogueImport) -> None:
    new = Q(action=CatalogueRowAction.CREATE)
    counts = this.rows.aggregate(
        created=Count("pk", filter=new & Q(state=CatalogueRowState.APPLIED)),
        applied=Count("pk", filter=~new & Q(state=CatalogueRowState.APPLIED)),
        partly=Count("pk", filter=Q(state=CatalogueRowState.PARTLY)),
        failed=Count("pk", filter=Q(state=CatalogueRowState.FAILED)),
    )
    for name, count in counts.items():
        setattr(this, name, count)
    this.save(update_fields=list(counts))


@transaction.atomic
def _finish(this: CatalogueImport, status: CatalogueJobStatus) -> bool:
    # First: it waits for the row being written, and none follows.
    if not _touch(this.job_id, CatalogueJobStatus.APPLYING, status=status):
        return False
    _count_applied(this)
    CatalogueJob.objects.filter(pk=this.job_id).update(done=this.gone_over)
    CatalogueImport.objects.filter(pk=this.pk).update(is_busy=False)
    return True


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


def purge() -> dict[str, int]:
    """Delete the files and the rows of imports past their week. The job and
    its counts stay."""
    purged = stranded = 0
    for this in list(
        CatalogueImport.objects.filter(
            is_busy=False, job__expires_at__lt=timezone.now()
        ).exclude(job__file="")
    ):
        try:
            purged += _purge(this.pk)
        except OSError:
            logger.exception(
                "Could not delete the files of catalogue import %s; leaving "
                "it as it is for the next run",
                this.job_id,
            )
            stranded += 1
    return {"purged": purged, "stranded": stranded}


@transaction.atomic
def _purge(import_id: int) -> bool:
    """Purge one import, unless it was applied since it was chosen, which
    keeps it for another week. ``start_applying`` waits for the same lock."""
    this = (
        CatalogueImport.objects.select_for_update()
        .filter(pk=import_id, is_busy=False)
        .first()
    )
    if this is None or not this.job.file or this.job.is_within_expiry:
        return False
    this.job.file.storage.delete(catalogue_file_name(this.job))
    this.report.storage.delete(catalogue_report_name(this))
    this.rows.all().delete()
    # What it made stays on record.
    this.names.filter(state=CatalogueNameState.WAITING).delete()
    CatalogueImport.objects.filter(pk=this.pk).update(report="")
    CatalogueJob.objects.filter(
        pk=this.job_id, status=CatalogueJobStatus.REVIEW
    ).update(status=CatalogueJobStatus.EXPIRED)
    CatalogueJob.objects.filter(pk=this.job_id).update(file="")
    return True
