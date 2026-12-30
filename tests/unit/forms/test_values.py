"""What each field takes, keeps and refuses."""

from __future__ import annotations

from typing import Any

import pytest
from django.utils import translation

from builder.forms import FIELDS, find_form
from forms.values import Refused, check
from tests.utils.builder_forms import form, form_page, node, options

CHOICES = {"a": "Red", "b": "Blue", "c": "Green"}


def field(field_type: str, **settings: Any):
    page = form_page(
        form({"f": node(field_type, options(**CHOICES), label="Q", **settings)})
    )
    found = find_form(page, "form_1")
    assert found is not None
    return found.fields[0]


@pytest.mark.parametrize(
    ("field_type", "settings", "sent", "kept"),
    [
        ("input", {}, "  Μαρία \n Π. ", "Μαρία Π."),
        ("input", {}, "a\x07b", "ab"),
        ("input", {"maxlength": 4}, "abcd", "abcd"),
        ("input", {"type": "email"}, "a@example.com", "a@example.com"),
        ("input", {"type": "tel"}, "+30 2310 924 440", "+30 2310 924 440"),
        (
            "input",
            {"type": "url"},
            "https://example.com/x?y=1",
            "https://example.com/x?y=1",
        ),
        ("input", {"type": "search"}, "<b>x</b>", "<b>x</b>"),
        ("textarea", {}, "one\r\n\r\ntwo ", "one\n\ntwo"),
        ("checkbox", {}, True, True),
        ("switch", {}, False, False),
        ("toggle", {}, None, False),
        ("input_number", {"min": 1, "max": 3}, 3, 3),
        ("input_number", {}, -2.5, -2.5),
        ("slider", {"min": 0, "max": 10}, 0, 0),
        ("input_rating", {}, 4.5, 4.5),
        ("input_rating", {}, 0, None),
        ("select", {}, "b", "Blue"),
        ("radio_group", {}, "a", "Red"),
        ("listbox", {"multiple": True}, ["c", "a"], ["Red", "Green"]),
        ("select_menu", {"multiple": True}, ["b", "b"], ["Blue"]),
        ("toggle_group", {"type": "single"}, "c", "Green"),
        ("toggle_group", {"type": "multiple"}, ["c"], ["Green"]),
        ("checkbox_group", {"max": 2}, ["a", "b"], ["Red", "Blue"]),
        ("input_menu", {}, "a", "Red"),
        ("input_menu", {"mode": "autocomplete"}, "Violet", "Violet"),
        ("input_date", {}, "2028-02-29", "2028-02-29"),
        (
            "input_date",
            {"granularity": "minute"},
            "2027-03-04T10:30",
            "2027-03-04T10:30",
        ),
        (
            "input_date",
            {"range": True},
            {"start": "2027-03-04", "end": "2027-03-04"},
            {"start": "2027-03-04", "end": "2027-03-04"},
        ),
        ("calendar", {"type": "month"}, "2027-03-01", "2027-03"),
        ("calendar", {"type": "year"}, "2027-01-01", "2027"),
        (
            "calendar",
            {"type": "month", "minValue": "2027-03-15"},
            "2027-03-01",
            "2027-03",
        ),
        (
            "calendar",
            {"multiple": True},
            ["2027-03-05", "2027-03-04"],
            ["2027-03-04", "2027-03-05"],
        ),
        ("input_time", {"maxValue": "17:00"}, "17:00", "17:00"),
        (
            "input_time",
            {"range": True},
            {"start": "09:00", "end": "17:30:15"},
            {"start": "09:00", "end": "17:30:15"},
        ),
        ("input_tags", {}, [" red ", "", "red wine"], ["red", "red wine"]),
        ("pin_input", {}, "ab12Ω", "ab12Ω"),
        ("pin_input", {"type": "number", "length": 4}, "0042", "0042"),
        ("color_picker", {}, "#A1b2C3", "#A1b2C3"),
        (
            "color_picker",
            {"format": "rgb"},
            "rgb(1, 2, 3)",
            "rgb(1, 2, 3)",
        ),
    ],
)
def test_what_is_kept(field_type, settings, sent, kept):
    value = check(field(field_type, **settings), sent)

    assert value == kept
    assert type(value) is type(kept)


@pytest.mark.parametrize(
    ("field_type", "settings", "sent", "code"),
    [
        ("input", {}, 5, "invalid"),
        ("input", {}, False, "invalid"),
        ("input", {}, ["a"], "invalid"),
        ("input", {}, "a\x00b", "invalid"),
        # ``chr``: xgettext warns at a lone surrogate written as an escape.
        ("input", {}, f"a{chr(0xD800)}b", "invalid"),
        ("input", {"maxlength": 3}, "abcd", "max_length"),
        ("input", {"maxlength": 3}, "😀😀", "max_length"),
        ("input", {"maxlength": 5000}, "a" * 501, "max_length"),
        ("input", {"minlength": 3}, "ab", "min_length"),
        ("input", {"type": "email"}, "a@example", "invalid"),
        ("input", {"type": "email"}, "a@example.com, b@x.gr", "invalid"),
        ("input", {"type": "tel"}, "call me at noon", "invalid"),
        ("input", {"type": "url"}, "javascript:alert(1)", "invalid"),
        ("input", {"type": "url"}, "example.com", "invalid"),
        ("textarea", {}, "a" * 5001, "max_length"),
        ("checkbox", {}, "true", "invalid"),
        ("checkbox", {}, 1, "invalid"),
        ("input_number", {}, "3", "invalid"),
        ("input_number", {}, True, "invalid"),
        ("input_number", {}, float("nan"), "invalid"),
        ("input_number", {}, 10**13, "max_value"),
        ("input_number", {}, 10**400, "max_value"),
        ("input_number", {"max": 2.5}, 10**400, "max_value"),
        ("slider", {}, -(10**400), "min_value"),
        ("input_rating", {}, 10**400, "max_value"),
        ("input_number", {"min": 0}, -1, "min_value"),
        ("slider", {"max": 0}, 1, "max_value"),
        ("input_rating", {}, 6, "max_value"),
        ("input_rating", {"length": 10}, -1, "min_value"),
        ("select", {}, "Red", "invalid_choice"),
        ("select", {}, "z", "invalid_choice"),
        ("select", {}, ["a"], "invalid_choice"),
        ("select", {"multiple": True}, "a", "invalid"),
        ("listbox", {"multiple": True}, ["a", {}], "invalid_choice"),
        ("checkbox_group", {"max": 1}, ["a", "b"], "too_many"),
        ("input_menu", {}, "Violet", "invalid_choice"),
        ("input_date", {}, "2027-02-29", "invalid"),
        ("input_date", {}, "20270301", "invalid"),
        ("input_date", {}, "2027-03-04T10:30", "invalid"),
        ("input_date", {"granularity": "hour"}, "2027-03-04", "invalid"),
        ("input_date", {"granularity": "hour"}, 5, "invalid"),
        ("input_date", {"minValue": "2027-03-05"}, "2027-03-04", "min_value"),
        ("input_date", {"maxValue": "2027-03-03"}, "2027-03-04", "max_value"),
        ("input_date", {"range": True}, "2027-03-04", "invalid"),
        (
            "input_date",
            {"range": True},
            {"start": "2027-03-05", "end": "2027-03-04"},
            "invalid",
        ),
        ("calendar", {"multiple": True}, "2027-03-04", "invalid"),
        ("input_time", {}, "24:00", "invalid"),
        ("input_time", {}, "9:00", "invalid"),
        ("input_time", {"minValue": "09:00"}, "08:59", "min_value"),
        ("input_tags", {"max": 1}, ["a", "b"], "too_many"),
        ("input_tags", {"maxLength": 2}, ["abc"], "max_length"),
        ("input_tags", {}, [1], "invalid"),
        ("pin_input", {}, "1234", "invalid"),
        ("pin_input", {"type": "number"}, "1234a", "invalid"),
        ("pin_input", {"type": "number"}, "1234٥", "invalid"),
        ("color_picker", {}, "red", "invalid"),
        ("color_picker", {}, "rgb(1, 2, 3)", "invalid"),
        ("color_picker", {"format": "hsl"}, "url(x)", "invalid"),
    ],
)
def test_what_is_refused(field_type, settings, sent, code):
    with pytest.raises(Refused) as refused:
        check(field(field_type, **settings), sent)

    assert refused.value.code == code
    assert refused.value.message


@pytest.mark.parametrize("field_type", sorted(FIELDS))
def test_a_required_field_is_filled_in(field_type):
    with pytest.raises(Refused) as refused:
        check(field(field_type, required=True), None)

    assert refused.value.code == "required"


@pytest.mark.parametrize(
    ("field_type", "sent"),
    [
        ("input", " \n"),
        ("input", "\x01"),
        ("checkbox", False),
        ("checkbox_group", []),
        ("input_tags", ["", " "]),
        ("input_rating", 0),
    ],
)
def test_a_field_left_as_it_was_is_empty(field_type, sent):
    with pytest.raises(Refused) as refused:
        check(field(field_type, required=True), sent)

    assert refused.value.code == "required"


@pytest.mark.parametrize(
    ("field_type", "settings", "sent", "greek", "english"),
    [
        (
            "input_number",
            {"max": 1500000},
            1500001,
            "Γράψτε έναν αριθμό έως 1.500.000.",
            "Enter a number up to 1,500,000.",
        ),
        (
            "input_number",
            {"min": 0.5},
            0,
            "Γράψτε έναν αριθμό από 0,5 και πάνω.",
            "Enter a number from 0.5 up.",
        ),
        (
            "input_date",
            {"minValue": "2027-03-05"},
            "2027-03-04",
            "Επιλέξτε 05/03/2027 ή αργότερα.",
            "Choose March 5, 2027 or later.",
        ),
        (
            "calendar",
            {"type": "month", "maxValue": "2027-03-05"},
            "2027-04-01",
            "Επιλέξτε Μάρτιος 2027 ή νωρίτερα.",
            "Choose March 2027 or earlier.",
        ),
        (
            "calendar",
            {"type": "year", "maxValue": "2027-03-05"},
            "2028-01-01",
            "Επιλέξτε 2027 ή νωρίτερα.",
            "Choose 2027 or earlier.",
        ),
        (
            "input_time",
            {"minValue": "09:00"},
            "08:00",
            "Επιλέξτε 09:00 ή αργότερα.",
            "Choose 09:00 or later.",
        ),
    ],
)
def test_a_limit_is_written_as_the_visitor_reads_it(
    field_type, settings, sent, greek, english
):
    for language, sentence in (("el", greek), ("en", english)):
        with translation.override(language), pytest.raises(Refused) as refused:
            check(field(field_type, **settings), sent)

        assert refused.value.message == sentence
