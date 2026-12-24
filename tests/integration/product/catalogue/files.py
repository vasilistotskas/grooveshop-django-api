"""A catalogue file as the import will read it: each cell by its column."""

from __future__ import annotations

import csv
import io
from typing import Any

from openpyxl import load_workbook

from product.catalogue import jobs
from product.catalogue.columns import COLUMNS
from product.catalogue.files import (
    CSV_DELIMITER,
    read_csv_text,
    read_xlsx_text,
)
from product.enum.catalogue import CatalogueFileFormat
from product.models import CatalogueJob, Product

KINDS = {column.key: column.kind for column in COLUMNS}


def export(
    user,
    products: list[Product],
    file_format=CatalogueFileFormat.XLSX,
    *,
    with_cost_price: bool = False,
    language: str = "en",
) -> CatalogueJob:
    job = jobs.request_export(
        user,
        [product.pk for product in products],
        file_format=file_format,
        with_cost_price=with_cost_price,
        language=language,
    )
    claimed = jobs.claim(job.pk, retrying=False)
    assert claimed is not None
    return jobs.write_export(claimed)


def cells_of(job: CatalogueJob) -> list[dict[str, Any]]:
    """The products of *job*'s file as they are in it."""
    with job.file.open("rb") as file:
        content = file.read()
    if job.file_format == CatalogueFileFormat.CSV:
        text = content.decode("utf-8-sig")
        keys, *rows = csv.reader(
            io.StringIO(text, newline=""), delimiter=CSV_DELIMITER
        )
    else:
        sheet = load_workbook(io.BytesIO(content))["Products"]
        keys, *rows = sheet.iter_rows(values_only=True)
    return [dict(zip(keys, row, strict=True)) for row in rows]


def values_of(job: CatalogueJob) -> list[dict[str, Any]]:
    """The products of *job*'s file, each cell read by its column."""
    unmarked = (
        read_csv_text
        if job.file_format == CatalogueFileFormat.CSV
        else read_xlsx_text
    )
    return [
        {
            key: KINDS[key].read(
                unmarked(cell) if isinstance(cell, str) else cell
            )
            for key, cell in row.items()
        }
        for row in cells_of(job)
    ]
