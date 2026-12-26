"""How a number a person typed is read: one rule for every form and import.

Greek writes 1.234,50 and English 1,234.50, and staff type both whatever
the page's language. So the marks decide, never the language:

=================  ==============  ====================================
typed              read as         why
=================  ==============  ====================================
``24,90``          24.90           one mark, not three digits after it
``24.90``          24.90           the same
``1234,5``         1234.5          the same
``,50`` ``.50``    0.50            the same
``0,125``          0.125           no thousand starts with a zero
``1234.567``       1234.567        a thousand has at most three digits
                                   before its mark
``1.234,50``       1234.50         two different marks: the last one
``1,234.50``       1234.50         stands before the decimals
``1.234.567``      1234567         one mark twice stands for thousands
``1.234``          refused         1234 or 1.234: nobody can tell
``1,234``          refused         the same
``24,``            refused         the decimals are missing
``1.23.45``        refused         not written as anybody writes one
``12,34,50``       refused         the same
``1 234,50``       refused         a space may be a typing slip
``24,90 €``        refused         only the number goes in the field
``1e3`` ``NaN``    refused         ``Decimal`` reads them, people do not
=================  ==============  ====================================

A box can itself show an unclear number (a weight of 1.234 g), and saving it
untouched must not be refused. So a form field accepts the very text its box
showed and asks about any other (``core.forms.numbers``): how many decimals
the column keeps says nothing, since the store settings keep a limit of 500
euros in a column with ten.
"""

from __future__ import annotations

import re
from decimal import Decimal

from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

#: 1.250 is 1250 to one person and 1,25 to another; 0.250 is one number.
_THOUSANDS_OR_DECIMALS = re.compile(r"[+-]?[1-9][0-9]{0,2}[.,][0-9]{3}")
_ONE_MARK = re.compile(r"[+-]?(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+)")
_GROUPED = re.compile(
    r"[+-]?[1-9][0-9]{0,2}"
    r"(?:(?:\.[0-9]{3})+(?:,[0-9]+)?|(?:,[0-9]{3})+(?:\.[0-9]+)?)"
)

NOT_A_NUMBER = _("This is not a number.")
THOUSANDS_OR_DECIMALS = _(
    "Write it without a mark for thousands and with two decimals: 1.250 can "
    "be 1250 or 1,25."
)


THOUSANDS_OR_WHOLE = _(
    "Write it without a mark for thousands: 2.000 can be 2000 or 2."
)


class NumberError(ValueError):
    """A text that is not one number to everybody, and why, for the person
    who typed it."""

    def __init__(self, why: StrOrPromise) -> None:
        super().__init__(why)
        self.why = why


def may_be_thousands(text: str) -> bool:
    """Whether the one mark in *text* can stand before decimals or
    thousands."""
    return bool(_THOUSANDS_OR_DECIMALS.fullmatch(text.strip()))


def two_readings(text: str) -> StrOrPromise:
    """Why *text*, which :func:`may_be_thousands`, is refused where a value
    may have any number of decimals, and how to write each of the two."""
    text = text.strip().replace(".", ",")
    small = text.rstrip("0").rstrip(",")
    return _(
        "This can be %(large)s or %(small)s. Write %(large)s for the first, "
        "or %(clear)s for the second."
    ) % {
        "large": text.replace(",", ""),
        "small": small,
        # Four decimals are nobody's thousands.
        "clear": small if len(small) < len(text) else f"{text}0",
    }


def without_trailing_zeros(value: Decimal) -> Decimal:
    """*value* as a person writes it: 750 for 750.000, never 7.5E+2."""
    return Decimal(f"{value.normalize():f}")


def read_number(text: str) -> Decimal:
    """The number *text* says, by the table above. Raises
    :class:`NumberError`."""
    text = text.strip()
    if may_be_thousands(text):
        raise NumberError(THOUSANDS_OR_DECIMALS)
    if _ONE_MARK.fullmatch(text):
        return Decimal(text.replace(",", "."))
    if _GROUPED.fullmatch(text):
        # The first mark parts the thousands, so any other is the decimals'.
        thousands = "." if "," not in text else ","
        if "." in text and "," in text:
            thousands = min(".,", key=text.index)
        whole = text.replace(thousands, "")
        return Decimal(whole.replace(",", "."))
    raise NumberError(NOT_A_NUMBER)
