"""Exports of other shop systems, as an import takes them.

``tests/fixtures/woocommerce`` has two files of a real WooCommerce 11.4.1,
one in Greek and one in English, made by the two scripts beside them."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

from product.catalogue import imports
from product.models import CatalogueImport
from tests.integration.product.catalogue.uploads import csv_file, requested
from vat.models import Vat

FILES = Path(__file__).parents[3] / "fixtures" / "woocommerce"

ANSWERS = {
    "prices_with_vat": True,
    "vat": {
        "class:": "24.0",
        "class:reduced-rate": "13.0",
        "untaxed": "0.0",
        "unknown": "24.0",
    },
    "language": "el",
    "brand_attribute": "",
}


def rates() -> None:
    for rate in (24, 13, 0):
        Vat.objects.get_or_create(value=rate)


def exported(language: str) -> bytes:
    return (FILES / f"{language}.csv").read_bytes()


def table_of(content: bytes) -> list[dict[str, str]]:
    text = io.StringIO(content.decode("utf-8-sig"), newline="")
    return list(csv.DictReader(text))


def of_woocommerce(*rows: dict[str, str]) -> bytes:
    """A file of *rows* with the English headings they need. A cell that a
    row leaves out is that of a plain product."""
    keys = ["ID", "Type", "SKU", "Name", "Published", "Regular price"]
    keys = list(dict.fromkeys([*keys, *(key for row in rows for key in row)]))
    first = {"Type": "simple", "Published": "1", "Regular price": "10"}
    lines = [
        first | {"ID": str(100 + place), "Name": f"P{place}"} | row
        for place, row in enumerate(rows)
    ]
    return csv_file(
        keys,
        *([line.get(key, "") for key in keys] for line in lines),
        separator=",",
    )


def asked(user, content: bytes, **choices: Any) -> CatalogueImport:
    """The import of *content*, waiting for its answers."""
    job = requested(user, content, **choices)
    assert imports.check(job.pk) is True
    this = CatalogueImport.objects.select_related("job").get(job=job)
    assert this.job.status == "ASKING", (this.refusal, this.notices)
    return this


def answered(
    user, content: bytes, choices: dict[str, Any] | None = None, **answers: Any
) -> CatalogueImport:
    """The import of *content*, checked with *answers*."""
    this = asked(user, content, **(choices or {}))
    imports.answer(this.job_id, ANSWERS | answers, create_structure=True)
    assert imports.check(this.job_id) is True
    return CatalogueImport.objects.select_related("job").get(pk=this.pk)
