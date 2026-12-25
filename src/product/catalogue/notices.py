"""What there is to say of an uploaded file as a whole, before its rows."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django import db
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from product.catalogue import checking, reading
from product.catalogue.files import STORE_ID, STORE_NAME
from product.catalogue.reading import FileRefused, Table
from product.enum.catalogue import CatalogueJobStatus
from product.models.catalogue_import import CatalogueImport

#: The same file applied since is worth a word.
SAME_FILE_WITHIN = timedelta(days=7)


def other_store(table: Table) -> str | None:
    """The name of the store the file is from, when that is not this one."""
    store = table.meta.get(STORE_ID)
    if not store or store == db.connection.schema_name:
        return None
    return str(table.meta.get(STORE_NAME) or store)


def refuse_useless(table: Table) -> None:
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


def notices_of(this: CatalogueImport, table: Table) -> list[dict[str, Any]]:
    """What there is to know of the file as a whole."""

    def notice(text: str, *, serious: bool = False) -> dict[str, Any]:
        return {"text": text, "serious": serious}

    found = [notice(str(remark)) for remark in table.remarks]
    if (store := other_store(table)) is not None:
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
        .exclude(undos__job__status=CatalogueJobStatus.DONE)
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
