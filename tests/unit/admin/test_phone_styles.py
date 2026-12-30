"""The rules of ``static/css/admin.css`` that no page can show a test: they
are read from the stylesheet, and their colours are measured."""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest
from django.conf import settings

WHITE = "oklch(100% 0 0)"


@pytest.fixture(scope="module")
def css() -> str:
    text = (Path(settings.SRC_DIR) / "static/css/admin.css").read_text(
        encoding="utf-8"
    )
    return re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)


def _rule(css: str, selector: str) -> dict[str, str]:
    """The declarations under *selector*, the last one of a selector list."""
    # Joined, not an f-string: xgettext misreads the braces in one.
    pattern = r"(?:^|[}{,])\s*" + re.escape(selector) + r"\s*\{([^}]*)\}"
    (body,) = re.findall(pattern, css)
    return dict(
        re.split(r":\s+", line.strip(), maxsplit=1)
        for line in body.split(";")
        if line.strip()
    )


def _luminance(colour: str) -> float:
    """WCAG's relative luminance of an ``oklch()`` colour (CSS Color 4)."""
    match = re.fullmatch(r"oklch\(([\d.]+)% ([\d.]+) ([\d.]+)\)", colour)
    assert match is not None, colour
    percent, chroma, hue = match.groups()
    light = float(percent) / 100
    a = float(chroma) * math.cos(math.radians(float(hue)))
    b = float(chroma) * math.sin(math.radians(float(hue)))
    long = (light + 0.3963377774 * a + 0.2158037573 * b) ** 3
    medium = (light - 0.1055613458 * a - 0.0638541728 * b) ** 3
    short = (light - 0.0894841775 * a - 1.2914855480 * b) ** 3
    red = 4.0767416621 * long - 3.3077115913 * medium + 0.2309699292 * short
    green = -1.2684380046 * long + 2.6097574011 * medium - 0.3413193965 * short
    blue = -0.0041960863 * long - 0.7034186147 * medium + 1.7076147010 * short
    red, green, blue = (min(max(each, 0), 1) for each in (red, green, blue))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(one: str, other: str) -> float:
    low, high = sorted((_luminance(one), _luminance(other)))
    return (high + 0.05) / (low + 0.05)


def _shade(value: str) -> str:
    """The colour ``var(--color-primary-400)`` is in this admin."""
    match = re.fullmatch(r"var\(--color-(\w+)-(\d+)\)", value)
    assert match is not None, value
    name, step = match.groups()
    return settings.UNFOLD["COLORS"][name][step]


def test_the_measure_knows_a_colour_that_is_too_weak():
    """What the links of a dark page had before, as the browser measured it."""
    colours = settings.UNFOLD["COLORS"]
    assert _contrast(WHITE, "oklch(0% 0 0)") == pytest.approx(21)
    assert _contrast(
        colours["primary"]["500"], colours["base"]["900"]
    ) == pytest.approx(3.88, abs=0.01)


def test_the_chosen_language_tab_reads(css):
    tab = _rule(css, "div.parler-language-tabs span.current")
    # parler writes the tab's name in white.
    assert _contrast(WHITE, _shade(tab["background-color"])) >= 4.5


@pytest.mark.parametrize("background", ["900", "800"])
def test_a_link_reads_on_a_dark_page_and_on_its_cards(css, background):
    link = _rule(css, '.dark .text-primary-600:not([class*="dark:text-"])')
    page = settings.UNFOLD["COLORS"]["base"][background]
    assert _contrast(_shade(link["color"]), page) >= 4.5


@pytest.mark.parametrize(
    ("theme", "page", "this_span"),
    [
        ("html:not(.dark)", WHITE, ("primary", "500")),
        ("html.dark", ("base", "900"), ("primary", "400")),
    ],
)
def test_the_bars_of_an_earlier_span_stay_behind_this_ones(
    css, theme, page, this_span
):
    """Told apart by how light they are, not by their colour alone, and still
    seen on the page (WCAG 2.2, 1.4.11)."""
    colours = settings.UNFOLD["COLORS"]
    tokens = _rule(css, theme)
    page = page if page == WHITE else colours[page[0]][page[1]]
    this = colours[this_span[0]][this_span[1]]
    earlier = _shade(tokens["--color-chart-earlier"])
    edge = _shade(tokens["--color-chart-earlier-edge"])

    assert _contrast(this, earlier) >= 3
    assert _contrast(edge, page) >= 3
    assert _contrast(this, page) > _contrast(earlier, page)


def test_the_palette_is_the_same_wherever_it_is_written():
    """Tailwind builds from its own copy: it cannot read the settings."""
    written = (settings.BASE_DIR / "tailwind/input.css").read_text("utf-8")
    colours = settings.UNFOLD["COLORS"]

    assert settings.UNFOLD_PLATFORM["COLORS"]["base"] == colours["base"]
    for name in ("base", "primary"):
        assert (
            dict(re.findall(rf"--color-{name}-(\d+): (oklch\(.+?\));", written))
            == colours[name]
        )


def test_save_alone_stays_at_the_bottom_of_a_phone(css):
    save = _rule(css, '#submit-row [name="_save"]')
    assert (save["position"], save["bottom"]) == ("sticky", "0.75rem")
    # Sticky ends where its box ends, so no box may hold it back.
    assert _rule(css, "#submit-row > div > .flex") == {"display": "contents"}


def test_the_button_of_the_tab_menu_has_its_place_before_it_shows(css):
    """Unfold measures the strip of tabs without it: up to 46px too wide."""
    assert _rule(css, "#tabs-items + .hidden") == {
        "display": "block",
        "visibility": "hidden",
    }


def test_a_tick_box_is_24px_to_press(css):
    # ``h-4`` is 16px.
    assert float(_rule(css, 'input[type="checkbox"].h-4')["zoom"]) * 16 == 24


def test_a_header_link_shows_only_its_icon_on_a_phone(css):
    assert _rule(css, ".header-link-text")["width"] == "1px"


def test_the_name_of_a_field_may_take_a_second_line(css):
    labels = ":is(.form-field, .form-checkbox, .form-row) label"
    assert _rule(css, f"{labels}.whitespace-nowrap") == {
        "white-space": "normal"
    }


def test_a_row_is_dragged_by_its_handle_on_a_phone(css):
    hidden = _rule(css, '.card-list [data-card=""]:not(.errors)')
    assert hidden == {"display": "none"}
    assert "display" not in _rule(css, '.card-list tbody [data-card="move"]')


def test_a_circle_stays_round_beside_a_long_name(css):
    assert _rule(css, ".card-list [data-card] .h-8") == {"flex-shrink": "0"}


def test_a_ticked_card_has_one_background(css):
    """The row keeps one of its own when it is ticked or hovered."""
    (body,) = re.findall(
        r"> \.data-row,\s*\.card-list > table > tbody > \.data-row > \*\s*"
        r"\{([^}]*)\}",
        css,
    )
    assert body.strip() == "background: none !important;"


def test_a_table_inside_the_details_of_a_row_stays_a_table(css):
    """The rows a gift card opens were laid out as cards in their turn."""
    reaching = [
        selector.strip()
        for selector in re.findall(r"[^{},]*\.card-list [^{]*(?=\{)", css)
        for each in re.split(r",\s*(?![^(]*\))", selector)
        if re.search(
            r"\.card-list (?:thead|tbody|td|tr|table|\.data-row"
            r"|:is\((?:table|td))(?![^,]*data-card)",
            each,
        )
    ]
    assert reaching == []
    opened = _rule(css, ".card-list > table > tbody > tr:not(.data-row) > td")
    assert opened["overflow-x"] == "auto"


def test_a_button_with_words_is_open_to_the_keyboard_as_one_with_an_icon():
    """Read from the script, which nothing here can run: whether an element
    is reached with Tab was decided after its icon was named, so what shows
    words (the theme's choices, "Filters") was passed by."""
    script = (
        Path(settings.SRC_DIR) / "static/admin/js/button_names.js"
    ).read_text(encoding="utf-8")
    bodies = dict(
        re.findall(
            r"\n  function (\w+)\(\w+\) \{\n(.*?)\n  \}\n", script, re.DOTALL
        )
    )
    assert bodies["prepare"].split() == [
        "name(element);",
        "openToKeyboard(element);",
    ]
    assert "tabIndex" not in bodies["name"]
    assert "element.tabIndex = 0;" in bodies["openToKeyboard"]
    # Words are enough, and they get no second name.
    assert (
        "!element.matches(NAMED) && !wordsOf(element)"
        in (bodies["openToKeyboard"])
    )
    assert "aria-label" not in bodies["openToKeyboard"]
