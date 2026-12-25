"""What only the whole of an uploaded file shows, once its last row is
checked."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import batched

from django.db.models import Count, Q
from django.utils.translation import gettext

from product.catalogue import cells, checking, groups, related
from product.catalogue.checked import Problem
from product.catalogue.relations import GROUP
from product.enum.catalogue import CatalogueNameKind, CatalogueRowAction
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportName,
    CatalogueImportRow,
)

#: Rows written together.
CHUNK = 500


def settle(this: CatalogueImport, checker: checking.Checker) -> None:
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
        sorted(wrong.keys() | settled.changes.keys()), CHUNK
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
                row.problems += [each.as_json() for each in wrong[row.number]]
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


def count_checked(this: CatalogueImport) -> None:
    warned = ~Q(problems=[]) & ~Q(
        action__in=(CatalogueRowAction.ERROR, CatalogueRowAction.LEFT_OUT)
    )
    counts = this.rows.aggregate(
        to_create=Count("pk", filter=Q(action=CatalogueRowAction.CREATE)),
        to_update=Count("pk", filter=Q(action=CatalogueRowAction.UPDATE)),
        to_delete=Count("pk", filter=Q(action=CatalogueRowAction.DELETE)),
        unchanged=Count("pk", filter=Q(action=CatalogueRowAction.UNCHANGED)),
        with_errors=Count("pk", filter=Q(action=CatalogueRowAction.ERROR)),
        with_warnings=Count("pk", filter=warned),
        left_out=Count("pk", filter=Q(action=CatalogueRowAction.LEFT_OUT)),
        may_alert=Count(
            "pk", filter=Q(action=CatalogueRowAction.UPDATE, may_alert=True)
        ),
    )
    for name, count in counts.items():
        setattr(this, name, count)
