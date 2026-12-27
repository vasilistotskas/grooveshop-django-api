"""An uploaded file as rows of our columns, whoever wrote it: one of ours as
it is, and another shop system's own export through its adapter. Nothing after
this knows the difference."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from django.utils import timezone

from product.catalogue import reading
from product.catalogue.adapted import Answers
from product.catalogue.reading import Table
from product.catalogue.shopify import gathered as shopify_gathered
from product.catalogue.shopify import headings as shopify_headings
from product.catalogue.shopify import rows as shopify_rows
from product.catalogue.woocommerce import headings, rows
from product.catalogue.woocommerce.gathered import gather
from product.enum.catalogue import CatalogueSource
from product.models.catalogue_import import CatalogueImport


class Asks(Exception):
    """The file does not say all that is needed to read it."""

    def __init__(
        self, source: CatalogueSource, questions: dict[str, Any]
    ) -> None:
        super().__init__(source)
        self.source = source
        self.questions = questions


@contextmanager
def opened(this: CatalogueImport, path: Path) -> Generator[Table]:
    """The file of the import *this* at *path*. Raises ``FileRefused``, also
    while its rows are read, and ``Asks`` until its questions have answers."""
    with reading.opened(path) as table:
        if headings.is_export(table.keys):
            # Twice: a variation can stand before the product it takes from.
            gathered = gather(table)
            source = CatalogueSource.WOOCOMMERCE
        elif shopify_headings.is_export(table.keys):
            shopify_file = shopify_gathered.gather(table)
            shopify_remarks = list(table.remarks)
            source = CatalogueSource.SHOPIFY
        else:
            yield table
            return
    if source == CatalogueSource.SHOPIFY:
        if this.answers is None:
            raise Asks(
                CatalogueSource.SHOPIFY,
                {
                    "taxes": sorted(shopify_file.taxes.items()),
                    "attributes": [],
                },
            )
        yield shopify_rows.adapted(
            shopify_file,
            Answers(**this.answers),
            table_remarks=shopify_remarks,
        )
        return
    if this.answers is None:
        raise Asks(
            CatalogueSource.WOOCOMMERCE,
            {
                "taxes": sorted(gathered.taxes.items()),
                "attributes": []
                if gathered.has_brands
                else sorted(gathered.attributes),
            },
        )
    with reading.opened(path) as table:
        yield rows.adapted(
            table, gathered, Answers(**this.answers), timezone.now()
        )
