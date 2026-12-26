"""A list on a phone: each row as a card.

Under Unfold's ``sm`` width ``src/static/css/admin.css`` lays a list's table
out as cards. It stays one table with one set of cells: the stylesheet only
hides the columns a card leaves out. A browser may drop a table's meaning once
its ``display`` changes, so ``admin/change_list_results.html`` writes the role
of each part out.

A card shows at most :data:`CARD_COLUMNS_MAX` columns: the first is its title,
each other one a line that starts with the column's name. An admin names them
in ``card_columns`` (``admin.base.BaseModelAdmin``); without that they are the
first ones of its ``list_display``. One more column may stand under the title
without its name (``card_subtitle``).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from itertools import zip_longest
from typing import Any

from django.utils.html import format_html
from django.utils.safestring import SafeString, mark_safe
from django.utils.text import capfirst

CARD_COLUMNS_MAX = 4

#: The tick box of the bulk actions, which Django puts before the columns.
TICK_BOX = "action_checkbox"


def _is_hidden(model_admin: Any, column: Any) -> bool:
    """The column that keeps the order of a list whose rows are dragged,
    which Unfold draws and hides (``hide_ordering_field``)."""
    return getattr(
        model_admin, "hide_ordering_field", False
    ) and column == getattr(model_admin, "ordering_field", None)


def card_columns(model_admin: Any, list_display: Iterable[Any]) -> list[Any]:
    """The columns on the card of *model_admin*'s list, its title first.

    *list_display* is what this reader's list shows: a column that
    ``get_list_display`` took out of it is not on the card either. An admin
    that is not ours (a package's, on Unfold's own class) has no choice to
    read.
    """
    shown = [
        column
        for column in list_display
        if column != TICK_BOX and not _is_hidden(model_admin, column)
    ]
    chosen = getattr(model_admin, "card_columns", ())
    if chosen:
        return [column for column in chosen if column in shown]
    return shown[:CARD_COLUMNS_MAX]


def card_places(model_admin: Any, list_display: Sequence[Any]) -> list[str]:
    """Where each column of *list_display* goes on the card, in its order:
    ``tick``, ``title``, ``subtitle``, ``1`` to ``3``, or an empty string for a
    column the card leaves out."""
    columns = card_columns(model_admin, list_display)
    places = []
    for column in list_display:
        if column == TICK_BOX:
            places.append("tick")
        elif column == getattr(model_admin, "card_subtitle", ""):
            places.append("subtitle")
        elif column not in columns:
            places.append("")
        else:
            places.append(str(columns.index(column) or "title"))
    return places


def _with_attributes(cell: str, attributes: SafeString) -> SafeString:
    """*cell*, the HTML of a ``<td>`` or ``<th>`` of Unfold's, with
    *attributes* added to its tag."""
    end = len("<td")
    return mark_safe(f"{cell[:end]}{attributes}{cell[end:]}")


def card_cell(cell: SafeString, place: str, label: str) -> SafeString:
    """*cell* with its role, its place on the card and its column's name.

    Unfold writes the cells in Python (``unfold_list.items_for_result``), so
    no template can add an attribute to them.
    """
    role = "rowheader" if cell.startswith("<th") else "cell"
    return _with_attributes(
        cell,
        format_html(
            ' role="{}" data-card="{}" data-label="{}"', role, place, label
        ),
    )


def actions_cell(html: SafeString) -> SafeString:
    """The cell of a row's own actions with its role, or nothing for a row
    that has none (Unfold's ``actions_row.html``)."""
    cell = html.strip()
    return _with_attributes(cell, mark_safe(' role="cell"')) if cell else html


def card_list(
    model_admin: Any,
    list_display: Sequence[Any],
    headers: Sequence[dict[str, Any]],
    results: Iterable[Any],
) -> dict[str, Any]:
    """What ``admin/change_list_results.html`` lays out: the headers and the
    rows of Unfold's table, each cell with its place on the card."""
    places = card_places(model_admin, list_display)
    labels = [
        "" if place == "tick" else capfirst(str(header["text"]))
        for header, place in zip(headers, places, strict=True)
    ]
    return {
        "headers": [
            {**header, "card": place}
            for header, place in zip(headers, places, strict=True)
        ],
        "rows": [
            {
                "result": result,
                # A form whose key is not hidden adds a cell of its own.
                "cells": [
                    card_cell(cell, place, label)
                    for cell, place, label in zip_longest(
                        result, places, labels, fillvalue=""
                    )
                ],
            }
            for result in results
        ],
        "sortable": [header for header in headers if header["sortable"]],
        "ticks": "tick" in places,
    }
