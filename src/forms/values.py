"""One answer, held to the field it answers.

Each field type of ``builder.forms.FIELDS`` has a check that takes what the
browser sent and gives what is kept, or raises :class:`Refused`. The rules are
the field's own settings in the released page; what the browser says about them
is never read. A choice is sent as the id of its option and kept as the words
the visitor saw.

The codes are DRF's own where the meaning is the same, so a client words them
once.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from datetime import date
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator, validate_email
from django.utils import formats
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from builder.forms import Field, takes_free_text
from core.utils.phone import is_phone_text

#: The longest text a field takes when its own settings name no limit, or a
#: higher one.
LONGEST_LINE = 500
LONGEST_TEXT = 5000
LONGEST_TAG = 200
#: The most items of a list: tags, chosen dates.
MOST_ITEMS = 50
#: The furthest number from zero, for a field with no limits of its own.
LARGEST_NUMBER = 10**12
#: Nuxt UI's own defaults, for a field that does not set them.
RATING_LENGTH = 5
PIN_LENGTH = 5

_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?")
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_COLOR = re.compile(r"[a-z]{3,4}\([0-9.,%/\s-]{1,60}\)")
#: What no text holds: PostgreSQL refuses a NUL and half a surrogate pair.
_NOT_TEXT = re.compile(r"[\x00\ud800-\udfff]")
_CONTROL = re.compile(r"[\x01-\x08\x0b-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s+")

_is_url = URLValidator(schemes=["http", "https"])

#: How a limit of an ISO text of this length is written for the visitor.
_DATE_FORMATS = {10: "DATE_FORMAT", 7: "YEAR_MONTH_FORMAT"}

#: How much of an ISO date a calendar of months or of years asks for.
_CALENDAR_PRECISION = {"month": 7, "year": 4}


class Refused(Exception):
    """An answer its field does not take: a stable code and a sentence."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


def _invalid(message: str) -> Refused:
    return Refused("invalid", message)


def _length(text: str) -> int:
    """As a browser counts it for ``minlength`` and ``maxlength``: in UTF-16
    units, two for an emoji."""
    return len(text.encode("utf-16-le")) // 2


def _clean_text(raw: Any, *, lines: bool = False) -> str:
    if not isinstance(raw, str) or _NOT_TEXT.search(raw):
        raise _invalid(_("Write a text."))
    if lines:
        text = raw.replace("\r\n", "\n").replace("\r", "\n")
        return _CONTROL.sub("", text).strip()
    return _CONTROL.sub("", _WHITESPACE.sub(" ", raw)).strip()


def _text_within(
    field: Field, raw: Any, *, longest: int, lines: bool = False
) -> str:
    text = _clean_text(raw, lines=lines)
    most = min(int(field.settings.get("maxlength") or longest), longest)
    least = int(field.settings.get("minlength") or 0)
    if _length(text) > most:
        raise Refused(
            "max_length",
            ngettext(
                "Write at most %(count)d character.",
                "Write at most %(count)d characters.",
                most,
            )
            % {"count": most},
        )
    if _length(text) < least:
        raise Refused(
            "min_length",
            ngettext(
                "Write at least %(count)d character.",
                "Write at least %(count)d characters.",
                least,
            )
            % {"count": least},
        )
    return text


def _line(field: Field, raw: Any) -> str:
    """``input``, by the ``type`` it declares; ``search`` and one without a
    type are plain text."""
    text = _text_within(field, raw, longest=LONGEST_LINE)
    kind = field.settings.get("type")
    if kind == "email":
        try:
            validate_email(text)
        except DjangoValidationError:
            raise _invalid(_("Enter a valid email address.")) from None
        # ``FormAnswer.email`` keeps it.
        if len(text) > 254:
            raise _invalid(_("Enter a valid email address."))
    elif kind == "url":
        try:
            _is_url(text)
        except DjangoValidationError:
            raise _invalid(
                _("Enter a full address, such as https://example.com.")
            ) from None
    elif kind == "tel" and not is_phone_text(text):
        raise _invalid(
            _("Enter a phone number, using digits and + ( ) - only.")
        )
    return text


def _paragraphs(field: Field, raw: Any) -> str:
    return _text_within(field, raw, longest=LONGEST_TEXT, lines=True)


def _yes_or_no(field: Field, raw: Any) -> bool:
    if not isinstance(raw, bool):
        raise _invalid(_("Answer yes or no."))
    return raw


def _number_between(raw: Any, least: float, most: float) -> int | float:
    # An integer is compared as it is: one of 400 digits fits no float.
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int | float)
        or (isinstance(raw, float) and not math.isfinite(raw))
    ):
        raise _invalid(_("Enter a number."))
    if raw < least:
        raise Refused(
            "min_value",
            _("Enter a number from %(limit)s up.") % {"limit": _as_read(least)},
        )
    if raw > most:
        raise Refused(
            "max_value",
            _("Enter a number up to %(limit)s.") % {"limit": _as_read(most)},
        )
    return raw


def _as_read(number: float) -> str:
    """1500000 as the visitor writes it: 1.500.000 in Greek."""
    return formats.number_format(number, force_grouping=True)


def _number(field: Field, raw: Any) -> int | float:
    least, most = field.settings.get("min"), field.settings.get("max")
    return _number_between(
        raw,
        -LARGEST_NUMBER if least is None else least,
        LARGEST_NUMBER if most is None else most,
    )


def _rating(field: Field, raw: Any) -> int | float:
    return _number_between(
        raw, 0, field.settings.get("length") or RATING_LENGTH
    )


def _is_multiple(field: Field) -> bool:
    if field.type == "checkbox_group":
        return True
    if field.type == "toggle_group":
        return field.settings.get("type") == "multiple"
    return bool(field.settings.get("multiple"))


def _items(raw: Any, most: int) -> list[Any]:
    if not isinstance(raw, list):
        raise _invalid(_("Send a list."))
    if len(raw) > most:
        raise Refused(
            "too_many",
            ngettext(
                "Choose at most %(count)d.", "Choose at most %(count)d.", most
            )
            % {"count": most},
        )
    return raw


def _choice(field: Field, raw: Any) -> str | list[str]:
    if takes_free_text(field.type, field.settings):
        return _line(field, raw)
    labels = {choice.id: choice.label for choice in field.choices}

    def label_of(value: Any) -> str:
        if not isinstance(value, str) or value not in labels:
            raise Refused(
                "invalid_choice", _("Choose one of the options offered.")
            )
        return labels[value]

    if not _is_multiple(field):
        return label_of(raw)
    most = int(field.settings.get("max") or len(labels))
    # In the order of the form, and each once.
    chosen = {value: label_of(value) for value in _items(raw, most)}
    return [
        chosen[choice.id] for choice in field.choices if choice.id in chosen
    ]


def _between(value: str, field: Field, precision: int) -> str:
    """*value*, an ISO date or time, inside the field's ``minValue`` and
    ``maxValue``: ISO texts sort as what they name."""
    least = str(field.settings.get("minValue") or "")
    most = str(field.settings.get("maxValue") or "")
    if least and value[:precision] < least[:precision]:
        raise Refused(
            "min_value",
            _("Choose %(limit)s or later.")
            % {"limit": _limit_as_read(least, precision)},
        )
    if most and value[:precision] > most[:precision]:
        raise Refused(
            "max_value",
            _("Choose %(limit)s or earlier.")
            % {"limit": _limit_as_read(most, precision)},
        )
    return value


def _limit_as_read(limit: str, precision: int) -> str:
    """A limit as the visitor's language writes it; a time and a year stay as
    they are. A release holds it to a real one
    (``builder.forms.form_issues``)."""
    name = _DATE_FORMATS.get(precision)
    if name is None:
        return limit[:precision]
    return formats.date_format(date.fromisoformat(limit), name)


def _range_or_one(
    field: Field, raw: Any, one: Callable[[Any], str]
) -> str | dict[str, str]:
    if not field.settings.get("range"):
        return one(raw)
    if not isinstance(raw, dict) or set(raw) != {"start", "end"}:
        raise _invalid(_("Choose a start and an end."))
    start, end = one(raw["start"]), one(raw["end"])
    if end < start:
        raise _invalid(_("The end is before the start."))
    return {"start": start, "end": end}


def _day(field: Field, raw: Any) -> str:
    """A day (``2027-03-04``), or what a coarser calendar asks for of it: a
    month (``2027-03``), a year (``2027``)."""
    if not isinstance(raw, str) or not _DATE.fullmatch(raw):
        raise _invalid(_("Choose a date."))
    try:
        date.fromisoformat(raw)
    except ValueError:
        raise _invalid(_("Choose a date.")) from None
    precision = _CALENDAR_PRECISION.get(str(field.settings.get("type")), 10)
    return _between(raw, field, precision)[:precision]


def _calendar(field: Field, raw: Any) -> str | list[str] | dict[str, str]:
    if field.settings.get("multiple") and not field.settings.get("range"):
        return sorted({_day(field, item) for item in _items(raw, MOST_ITEMS)})
    return _range_or_one(field, raw, lambda item: _day(field, item))


def _day_and_time(field: Field, raw: Any) -> str:
    day, separator, time = str(raw).partition("T")
    if not separator or not _TIME.fullmatch(time):
        raise _invalid(_("Choose a date and a time."))
    return f"{_day(field, day)}T{time}"


def _date(field: Field, raw: Any) -> str | dict[str, str]:
    """``input_date``: a day, with a time when its ``granularity`` is finer."""
    with_time = field.settings.get("granularity") in {
        "hour",
        "minute",
        "second",
    }
    one = _day_and_time if with_time else _day
    return _range_or_one(field, raw, lambda item: one(field, item))


def _time(field: Field, raw: Any) -> str | dict[str, str]:
    def one(item: Any) -> str:
        if not isinstance(item, str) or not _TIME.fullmatch(item):
            raise _invalid(_("Choose a time."))
        return _between(item, field, len("HH:MM"))

    return _range_or_one(field, raw, one)


def _tags(field: Field, raw: Any) -> list[str]:
    most = min(int(field.settings.get("max") or MOST_ITEMS), MOST_ITEMS)
    longest = min(
        int(field.settings.get("maxLength") or LONGEST_TAG), LONGEST_TAG
    )
    tags = [_clean_text(item) for item in _items(raw, most)]
    if any(_length(tag) > longest for tag in tags):
        raise Refused(
            "max_length",
            ngettext(
                "Write at most %(count)d character.",
                "Write at most %(count)d characters.",
                longest,
            )
            % {"count": longest},
        )
    return [tag for tag in tags if tag]


def _pin(field: Field, raw: Any) -> str:
    text = _clean_text(raw)
    length = int(field.settings.get("length") or PIN_LENGTH)
    digits_only = field.settings.get("type") == "number"
    if len(text) != length or (
        digits_only and not (text.isascii() and text.isdigit())
    ):
        raise _invalid(
            ngettext(
                "Fill in the %(count)d box.",
                "Fill in all %(count)d boxes.",
                length,
            )
            % {"count": length}
        )
    return text


def _color(field: Field, raw: Any) -> str:
    text = _clean_text(raw)
    shape = (
        _HEX_COLOR if field.settings.get("format") in {None, "hex"} else _COLOR
    )
    if not shape.fullmatch(text):
        raise _invalid(_("Choose a colour."))
    return text


CHECKS: dict[str, Callable[[Field, Any], Any]] = {
    "calendar": _calendar,
    "checkbox": _yes_or_no,
    "checkbox_group": _choice,
    "color_picker": _color,
    "input": _line,
    "input_date": _date,
    "input_menu": _choice,
    "input_number": _number,
    "input_rating": _rating,
    "input_tags": _tags,
    "input_time": _time,
    "listbox": _choice,
    "pin_input": _pin,
    "radio_group": _choice,
    "select": _choice,
    "select_menu": _choice,
    "slider": _number,
    "switch": _yes_or_no,
    "textarea": _paragraphs,
    "toggle": _yes_or_no,
    "toggle_group": _choice,
}


def _is_blank(raw: Any) -> bool:
    return isinstance(raw, str) and not _CONTROL.sub("", raw).strip()


def _is_left_empty(field: Field, raw: Any) -> bool:
    """Whether the visitor left the field as it was: nothing, only spaces, an
    empty list, a rating of no stars, a box not ticked."""
    if isinstance(raw, list):
        return all(_is_blank(item) for item in raw)
    if isinstance(raw, bool):
        return CHECKS[field.type] is _yes_or_no and not raw
    if field.type == "input_rating" and raw == 0:
        return True
    return raw is None or _is_blank(raw)


def check(field: Field, raw: Any) -> Any:
    """What is kept of *raw*, the answer to *field*: ``None`` for a field left
    empty (``False`` for a box not ticked), or :class:`Refused`."""
    yes_or_no = CHECKS[field.type] is _yes_or_no
    if _is_left_empty(field, raw):
        if field.required:
            raise Refused(
                "required",
                _("Tick this to go on.")
                if yes_or_no
                else _("This field is required."),
            )
        return False if yes_or_no else None
    return CHECKS[field.type](field, raw)
