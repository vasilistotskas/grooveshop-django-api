"""The turnover page's section on receipts and months, and its exports.

Which documents are in it is ``order.reporting.month_edges``; this module lays
them out: on the page a summary of every list and a table for each that has
something in it, in a file one sheet with every list in long form.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from django import urls
from django.contrib.admin import AdminSite
from django.utils.formats import date_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from admin.displays import link_cell
from admin.reports import (
    COUNT,
    MAX_PAGE_ROWS,
    MONEY,
    Column,
    Kind,
    display,
    right,
)
from order.reporting.month_edges import Edge, EdgeList, Entry

#: What a list's documents are counted by in the list's month: the total to
#: change when the two are reconciled.
_COUNTED_BY = {
    Edge.NOT_LEFT: _("myDATA only"),
    Edge.EARLIER_RECEIPT: _("This report only"),
    Edge.NO_RECEIPT_YET: _("This report only"),
    Edge.LATE_RECEIPT: _("myDATA only"),
    Edge.CANCELED: _("Neither"),
    Edge.CREDIT: _("myDATA only"),
    Edge.RETURN: _("This report only"),
}

_AMOUNTS = [
    Column(_("Net"), lambda row: row.net, MONEY),
    Column(_("VAT"), lambda row: row.vat, MONEY),
    Column(_("Gross"), lambda row: row.gross, MONEY),
]


@dataclass(frozen=True)
class _DateColumn:
    header: Any
    value: Callable[[Entry], date | None]


_DATES = [
    _DateColumn(_("Issue Date"), lambda entry: entry.issued),
    _DateColumn(_("Left the store"), lambda entry: entry.left),
]
_RETURNED = _DateColumn(_("Returned"), lambda entry: entry.returned)


def _table(edges: EdgeList, site: AdminSite) -> dict[str, Any]:
    dates = [*_DATES]
    if edges.edge in {Edge.CREDIT, Edge.RETURN}:
        dates.append(_RETURNED)
    change = f"{site.name}:order_order_change"

    def cells(entry: Entry) -> list[Any]:
        return [
            link_cell(
                urls.reverse(change, args=[entry.order_id]),
                f"#{entry.order_id}",
            ),
            entry.document or "—",
            entry.mark or "—",
            *(
                date_format(day, "SHORT_DATE_FORMAT") if day else "—"
                for day in (column.value(entry) for column in dates)
            ),
            *(right(display(c.kind, c.value(entry))) for c in _AMOUNTS),
        ]

    return {
        "headers": [
            gettext("Order"),
            gettext("Receipt or credit document"),
            gettext("MARK"),
            *(str(column.header) for column in dates),
            *(right(column.header) for column in _AMOUNTS),
        ],
        "rows": [
            *(cells(entry) for entry in edges.entries[:MAX_PAGE_ROWS]),
            [
                gettext("Total"),
                "",
                "",
                *("" for _column in dates),
                *(right(display(c.kind, c.value(edges))) for c in _AMOUNTS),
            ],
        ],
    }


def receipts_section(lists: list[EdgeList], site: AdminSite) -> dict[str, Any]:
    """What the page shows of ``lists``."""
    return {
        "summary": {
            "headers": [
                gettext("List"),
                gettext("Counted in the month by"),
                right(gettext("Count")),
                *(right(column.header) for column in _AMOUNTS),
            ],
            "rows": [
                [
                    edges.edge.label,
                    _COUNTED_BY[edges.edge],
                    right(display(COUNT, edges.count)),
                    *(right(display(c.kind, c.value(edges))) for c in _AMOUNTS),
                ]
                for edges in lists
            ],
        },
        "lists": [
            {
                "title": f"{edges.edge.label} ({edges.count})",
                "table": _table(edges, site),
                "cut_at": MAX_PAGE_ROWS
                if edges.count > MAX_PAGE_ROWS
                else None,
            }
            for edges in lists
            if edges.entries
        ],
    }


def receipts_sheet(lists: list[EdgeList]) -> list[list[Any]]:
    """Headings, then every list in long form: its documents and a row with
    how many they are and what they add up to. ISO dates, the MARK as text
    (a spreadsheet rounds a number that long)."""
    dates = [*_DATES, _RETURNED]
    rows: list[list[Any]] = [
        [
            gettext("List"),
            gettext("Order"),
            gettext("Receipt or credit document"),
            gettext("MARK"),
            *(str(column.header) for column in dates),
            *(str(column.header) for column in _AMOUNTS),
        ]
    ]
    for edges in lists:
        label = str(edges.edge.label)
        rows += [
            [
                label,
                str(entry.order_id),
                entry.document,
                str(entry.mark or ""),
                *(
                    day.isoformat() if day else ""
                    for day in (column.value(entry) for column in dates)
                ),
                *(column.value(entry) for column in _AMOUNTS),
            ]
            for entry in edges.entries
        ]
        rows.append(
            [
                label,
                gettext("Total (%(count)s)") % {"count": edges.count},
                *("" for _cell in range(2 + len(dates))),
                *(column.value(edges) for column in _AMOUNTS),
            ]
        )
    return rows


RECEIPTS_KINDS: list[Kind] = ["text"] * (4 + len(_DATES) + 1) + [
    column.kind for column in _AMOUNTS
]
