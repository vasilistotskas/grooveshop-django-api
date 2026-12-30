"""How Django reads a form out of a page, and what stops its release."""

from __future__ import annotations

import pytest

from builder.forms import (
    FIELDS,
    Choice,
    find_form,
    form_issues,
    is_switched_off,
)
from tests.utils.builder import document
from tests.utils.builder_forms import form, form_page, node, options
from tests.utils.builder_validation import codes

FIELD = "/sections/free_1/blocks/form_1/blocks/f"


def one_field(field, **settings):
    return form_page(form({"f": field}, **settings))


class TestReadingAForm:
    def test_the_fields_come_in_the_order_the_page_draws_them(self):
        page = form_page(
            form(
                {
                    "first": node("input", label="First"),
                    "box": node(
                        "box", {"inside": node("textarea", label="Inside")}
                    ),
                    "last": node("checkbox", label="Last", required=True),
                }
            )
        )

        found = find_form(page, "form_1")
        assert found is not None

        assert [(f.id, f.type, f.label, f.required) for f in found.fields] == [
            ("first", "input", "First", False),
            ("inside", "textarea", "Inside", False),
            ("last", "checkbox", "Last", True),
        ]
        assert (found.name, found.purpose, found.closed) == (
            "Quote",
            "To answer you.",
            False,
        )

    def test_a_field_the_visitor_cannot_fill_in_is_not_asked(self):
        page = form_page(
            form(
                {
                    "off": node("input", label="Off", disabled=True),
                    "read": node("input", label="Read", readonly=True),
                    "hidden": node("input", label="Hidden")
                    | {"disabled": True},
                    "asked": node("input", label="Asked"),
                }
            )
        )

        found = find_form(page, "form_1")
        assert found is not None
        assert [f.id for f in found.fields] == ["asked"]

    def test_an_option_that_cannot_be_chosen_is_not_offered(self):
        choices = options(a="Red", b="Blue", c="Green")
        choices["b"]["settings"]["disabled"] = True
        choices["c"]["disabled"] = True
        page = one_field(node("select", choices, label="Colour"))

        found = find_form(page, "form_1")
        assert found is not None
        (field,) = found.fields

        assert field.choices == (Choice("a", "Red"),)

    def test_a_form_is_found_wherever_it_is_placed(self):
        inner = form({"f": node("input", label="Name")}, name="Inner")
        page = document(
            ("a", node("banner")),
            (
                "b",
                node("free_section", {"c": node("box", {"form_9": inner})}),
            ),
        )

        found = find_form(page, "form_9")
        assert found is not None
        assert found.name == "Inner"
        assert find_form(page, "c") is None

    def test_a_hidden_section_shows_no_form(self):
        page = one_field(node("input", label="Name"))
        page["sections"]["free_1"]["disabled"] = True

        assert find_form(page, "form_1") is None


class TestWhatStopsARelease:
    def test_a_whole_form_is_released(self):
        page = one_field(node("select", options(a="Red"), label="Colour"))

        assert form_issues(page) == []

    def test_a_page_without_a_form_has_nothing_to_say(self):
        assert form_issues(document(("a", node("banner")))) == []

    @pytest.mark.parametrize("empty", ["", "  "])
    def test_a_form_says_its_name_and_its_purpose(self, empty):
        page = one_field(node("input", label="Name"), name=empty, purpose=empty)

        assert codes(form_issues(page)) == {
            "/sections/free_1/blocks/form_1/settings/name": "form_name_missing",
            "/sections/free_1/blocks/form_1/settings/purpose": (
                "form_purpose_missing"
            ),
        }

    def test_a_form_asks_something(self):
        page = one_field(node("input", label="Name", disabled=True))

        assert codes(form_issues(page)) == {
            "/sections/free_1/blocks/form_1/blocks": "form_without_fields"
        }

    @pytest.mark.parametrize("field_type", sorted(FIELDS))
    def test_every_field_has_a_label(self, field_type):
        page = one_field(node(field_type, options(a="Red")))

        assert codes(form_issues(page)) == {
            f"{FIELD}/settings/label": "field_label_missing"
        }

    def test_a_choice_offers_something(self):
        page = one_field(node("radio_group", {}, label="Colour"))

        assert codes(form_issues(page)) == {
            f"{FIELD}/blocks": "field_choices_missing"
        }

    def test_an_option_has_a_label(self):
        page = one_field(node("select", options(a="Red", b=""), label="Colour"))

        assert codes(form_issues(page)) == {
            f"{FIELD}/blocks/b/settings/label": "choice_label_missing"
        }

    def test_a_menu_that_only_suggests_needs_no_option(self):
        page = one_field(
            node("input_menu", {}, label="Town", mode="autocomplete")
        )

        assert form_issues(page) == []

    @pytest.mark.parametrize(
        ("field_type", "low", "high"),
        [
            ("input_number", {"min": 5}, {"max": 4}),
            ("textarea", {"minlength": 9}, {"maxlength": 8}),
            (
                "input_date",
                {"minValue": "2027-02-01"},
                {"maxValue": "2027-01-31"},
            ),
        ],
    )
    def test_a_field_can_be_answered(self, field_type, low, high):
        (name,) = low
        page = one_field(node(field_type, label="How", **low, **high))

        assert codes(form_issues(page)) == {
            f"{FIELD}/settings/{name}": "field_limits_contradict"
        }

    @pytest.mark.parametrize(
        ("field_type", "limit"),
        [
            ("input_date", "2027-02-31"),
            ("input_date", "20270201"),
            ("calendar", "tomorrow"),
            ("input_time", "9:00"),
            ("input_time", "24:00"),
        ],
    )
    def test_a_limit_is_a_real_date_or_time(self, field_type, limit):
        page = one_field(node(field_type, label="When", minValue=limit))

        assert codes(form_issues(page)) == {
            f"{FIELD}/settings/minValue": "field_limit_invalid"
        }

    def test_a_form_takes_no_files(self):
        page = one_field(node("file_upload", label="Drawing"))

        assert codes(form_issues(page)) == {FIELD: "field_not_supported"}

    def test_what_is_hidden_stops_nothing(self):
        page = one_field(node("input", label="Name"))
        blocks = page["sections"]["free_1"]["blocks"]["form_1"]
        blocks["blocks"]["g"] = node("select", {}) | {"disabled": True}
        blocks["blockOrder"].append("g")

        assert form_issues(page) == []


class TestSwitchedOff:
    @pytest.mark.parametrize("hides", ["the form", "its section"])
    def test_a_hidden_form_is(self, hides):
        page = one_field(node("input", label="Name"))
        section = page["sections"]["free_1"]
        hidden = section["blocks"]["form_1"] if hides == "the form" else section
        hidden["disabled"] = True

        assert is_switched_off(page, "form_1") is True

    def test_a_form_that_takes_no_answers_is(self):
        page = one_field(node("input", label="Name"), disabled=True)

        assert is_switched_off(page, "form_1") is True

    @pytest.mark.parametrize("form_id", ["form_1", "form_2", "f"])
    def test_one_that_shows_or_is_not_there_is_not(self, form_id):
        page = one_field(node("input", label="Name", disabled=True))

        assert is_switched_off(page, form_id) is False

    def test_a_page_that_is_gone_says_nothing(self):
        assert is_switched_off(None, "form_1") is False
