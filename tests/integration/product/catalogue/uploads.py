"""Files as a merchant uploads them, and what an import makes of them."""

from __future__ import annotations

import csv
import io
from typing import Any

from django.core.files.base import ContentFile
from openpyxl import Workbook

from product.catalogue import imports
from product.models import CatalogueImport, CatalogueImportRow, CatalogueJob


def csv_file(
    *rows: list[Any], separator: str = ";", encoding: str = "utf-8"
) -> bytes:
    text = io.StringIO(newline="")
    csv.writer(text, delimiter=separator).writerows(rows)
    return text.getvalue().encode(encoding)


def xlsx_file(*rows: list[Any], title: str = "Products", **meta: Any) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    if meta:
        sheet = workbook.create_sheet("_meta")
        for pair in meta.items():
            sheet.append(pair)
    return saved(workbook)


def saved(workbook: Workbook) -> bytes:
    content = io.BytesIO()
    workbook.save(content)
    return content.getvalue()


def requested(user, content: bytes, **choices: Any) -> CatalogueJob:
    """The import of *content*, not checked yet. The choices are those the
    upload page starts with."""
    return imports.request_import(
        user,
        ContentFile(content, name="upload"),
        **{
            "may_set_cost": False,
            "language": "en",
            "publish_new": False,
            "create_names": True,
            "create_structure": False,
            "replace_pictures": False,
            "refetch_pictures": False,
            **choices,
        },
    )


def uploaded(user, content: bytes, **choices: Any) -> CatalogueImport:
    """The import of *content*, checked."""
    job = requested(user, content, **choices)
    assert imports.check(job.pk) is True
    return CatalogueImport.objects.select_related("job").get(job=job)


def rows_of(this: CatalogueImport) -> list[CatalogueImportRow]:
    return list(this.rows.all())


def problems(row: CatalogueImportRow) -> list[tuple[str, str]]:
    """(column, "error" or "warning") of each problem of *row*."""
    return [
        (each["column"], "error" if each["blocks"] else "warning")
        for each in row.problems
    ]


def apply_the_rest(this: CatalogueImport) -> None:
    """Every chunk that is left, those of the pictures too."""
    more = True
    while more:
        try:
            more = imports.apply_chunk(this.job_id)
        except imports.NotItsTurn:
            continue


def apply_all(this: CatalogueImport, user, *, skip_errors: bool = False):
    """Apply *this* as its page does, chunk after chunk."""
    imports.start_applying(
        this.job_id, user, skip_errors=skip_errors, may_set_cost=True
    )
    apply_the_rest(this)
    this = CatalogueImport.objects.select_related("job").get(pk=this.pk)
    return this


def undo_of(this: CatalogueImport, user) -> CatalogueImport:
    """The undo of *this*, worked out and not applied."""
    job = imports.request_undo(this.job_id, user, language="en")
    assert imports.check(job.pk) is True
    return CatalogueImport.objects.select_related("job", "undoes").get(job=job)


def undone(this: CatalogueImport, user) -> CatalogueImport:
    """The undo of *this*, applied."""
    return apply_all(undo_of(this, user), user)


def told(row: CatalogueImportRow) -> list[tuple[str, str]]:
    """(column, text) of each problem of *row*."""
    return [(each["column"], each["text"]) for each in row.problems]
