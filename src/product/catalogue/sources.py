"""An uploaded file as rows of our columns, whoever wrote it: one of ours as
it is, and another shop system's own export through its adapter. Nothing after
this knows the difference."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from product.catalogue import reading
from product.catalogue.adapted import Adapter, Answers
from product.catalogue.reading import Table
from product.catalogue.shopify import rows as shopify
from product.catalogue.woocommerce import rows as woocommerce
from product.enum.catalogue import CatalogueSource
from product.models.catalogue_import import CatalogueImport

#: Every file that is not ours; another shop system is one more.
_ADAPTERS: tuple[Adapter[Any], ...] = (woocommerce.ADAPTER, shopify.ADAPTER)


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
        adapter = next(
            (each for each in _ADAPTERS if each.is_export(table.keys)), None
        )
        if adapter is None:
            yield table
            return
        gathered = adapter.gather(table)
    if this.answers is None:
        raise Asks(adapter.source, gathered.questions)
    with reading.opened(path) as table:
        yield adapter.adapted(table, gathered, Answers(**this.answers))
