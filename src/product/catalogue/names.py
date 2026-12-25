"""The rows of one kind by the names a file calls them by.

The export asks what to write for a row and the import which row a name
means, both here, so a name the export writes is found again: one that does
not pick out its row alone is written as its number.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence

from django.utils.translation import gettext_lazy as _

from admin.search import fold
from product.catalogue.cells import CellError, Name, Ref, tidy

SEVERAL = _(
    'Your store has "%(name)s" more than once: %(numbers)s. Write the number '
    "of the one you mean instead of its name, for example %(first)s."
)
NO_SUCH_NUMBER = _("Your store has no %(number)s here.")


class Names:
    """Rows in the order the store shows them, each with its name in every
    language, the store's first and ``""`` where it has none.

    A name is looked for in the store's language, then in the others. A row
    without one in the store's language goes by the first it has."""

    def __init__(
        self,
        rows: Iterable[tuple[int, Sequence[str]]] = (),
        *,
        any_case: bool = False,
    ) -> None:
        self._shown: dict[int, str] = {}
        #: Name to rows: by the name shown, by each language's, and in any
        #: letter case where that is no other name.
        self._levels: list[dict[str, list[int]]] = [defaultdict(list)]
        self._any_case: dict[str, list[int]] = defaultdict(list)
        self._folded: dict[str, str] = {}
        for pk, names in rows:
            keys = [tidy(name) for name in names]
            shown = next(filter(None, keys), "")
            self._shown[pk] = shown
            for level, key in enumerate([shown, *keys[1:]]):
                if level == len(self._levels):
                    self._levels.append(defaultdict(list))
                if key:
                    self._levels[level][key].append(pk)
            if shown:
                self._folded.setdefault(fold(shown), shown)
                if any_case:
                    self._any_case[shown.casefold()].append(pk)
        self._place = {pk: place for place, pk in enumerate(self._shown)}

    def __contains__(self, pk: int | None) -> bool:
        return pk in self._shown

    def __iter__(self) -> Iterator[int]:
        return iter(self._shown)

    def in_order(self, ids: Iterable[int]) -> list[int]:
        """Those of *ids* that are here, in the store's order."""
        return sorted(
            self._shown.keys() & set(ids), key=self._place.__getitem__
        )

    def named(self, name: str) -> list[int]:
        """Every row *name* can mean."""
        key = tidy(name)
        for level in self._levels:
            if found := level.get(key):
                return found
        return self._any_case.get(key.casefold(), [])

    def shown(self, pk: int) -> str:
        """The name of the row *pk*, whether or not others have it too."""
        return self._shown[pk]

    def alike(self, name: str) -> list[int]:
        """As ``named``, else the rows of the name that is ``near`` it."""
        return self.named(name) or self.named(self.near(name))

    def written(self, pk: int) -> Name:
        """What a file calls the row *pk*."""
        shown = self._shown[pk]
        return shown if shown and self.named(shown) == [pk] else Ref(pk)

    def near(self, name: str) -> str:
        """The name of a row that *name* is but for its accents or its letter
        case, if there is one."""
        return self._folded.get(fold(tidy(name)), "")

    def pick(self, name: Name) -> int | None:
        """The row *name* means; ``None`` when none has it. Raises
        ``CellError`` for a name of several and a number of none."""
        if isinstance(name, Ref):
            if name.id in self:
                return name.id
            raise CellError(NO_SUCH_NUMBER % {"number": name})
        found = self.named(name)
        if len(found) > 1:
            raise CellError(
                SEVERAL
                % {
                    "name": tidy(name),
                    "numbers": ", ".join(str(Ref(pk)) for pk in found),
                    "first": Ref(found[0]),
                }
            )
        return found[0] if found else None
