"""WCAG 2.2 contrast and the theme rules, against the storefront's cases.

``tests/fixtures/builder/contrast-cases.json`` is copied and pinned
(``.github/scripts/sync_upstream_sources.py``); the storefront runs the same
file against ``shared/utils/contrast.ts``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from builder import contrast

FIXTURE = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "builder"
        / "contrast-cases.json"
    ).read_text(encoding="utf-8")
)
RULES = contrast.parse_rules(FIXTURE["rules"])
#: A rule's name in both languages, as the catalogue gives it.
LABEL = {"el": "Κείμενο, φωτεινό", "en": "Text, light"}


@pytest.mark.parametrize(
    "case", FIXTURE["cases"], ids=[c["why"] for c in FIXTURE["cases"]]
)
def test_the_ratio_of_two_colours(case):
    got = contrast.ratio(case["foreground"], case["background"])

    assert contrast.format_ratio(got) == case["ratio"]


# A side the page draws mixed, ``color-mix(in oklab, ...)``: the storefront's
# ``mixOklab`` computed these, and Django must mix to the same byte.
@pytest.mark.parametrize(
    "case", FIXTURE["mixes"], ids=[c["why"] for c in FIXTURE["mixes"]]
)
def test_a_mix_as_the_page_draws_it(case):
    mixed = contrast.mix_oklab(case["mix"], case["toward"], case["percent"])

    assert mixed == case["mixed"]
    assert (
        contrast.format_ratio(contrast.ratio(mixed, case["against"]))
        == (case["ratio"])
    )


class TestAMixedSide:
    RULE = {
        "id": "accent-text-dark",
        "foreground": {
            "mix": "/colors/dark/accent",
            "toward": "#ffffff",
            "percent": 20,
        },
        "background": "#464646",
        "min": 4.5,
        "severity": "warning",
        "label": LABEL,
    }

    def test_is_judged_as_drawn_and_reported_at_what_it_mixes(self):
        (rule,) = contrast.parse_rules([self.RULE])

        (outcome,) = contrast.evaluate(
            [rule], {"colors": {"dark": {"accent": "#ff3cc3"}}}
        )

        assert contrast.format_ratio(outcome.ratio) == "3.81"
        assert not outcome.passed
        assert rule.path == "/colors/dark/accent"

    @pytest.mark.parametrize(
        "foreground",
        [
            {"mix": "red", "toward": "#ffffff", "percent": 20},
            {"mix": "/colors/dark/accent", "toward": "#ffffff", "percent": 120},
            {"mix": "/colors/dark/accent", "percent": 20},
        ],
        ids=["not a colour", "past 100%", "nothing to mix toward"],
    )
    def test_a_malformed_mix_is_refused_when_the_catalogue_is_read(
        self, foreground
    ):
        with pytest.raises((ValueError, KeyError)):
            contrast.parse_rules([{**self.RULE, "foreground": foreground}])


@pytest.mark.parametrize(
    "case", FIXTURE["boundaries"], ids=[c["why"] for c in FIXTURE["boundaries"]]
)
def test_the_unrounded_ratio_decides(case):
    got = contrast.ratio(case["foreground"], case["background"])

    assert (got >= case["min"]) is case["pass"]


@pytest.mark.parametrize(
    "theme", FIXTURE["themes"], ids=[t["why"] for t in FIXTURE["themes"]]
)
def test_the_rules_over_a_whole_theme(theme):
    outcomes = contrast.evaluate(RULES, theme["settings"])

    assert [
        {
            "id": o.rule.id,
            "ratio": contrast.format_ratio(o.ratio),
            "pass": o.passed,
            "path": o.rule.path,
        }
        for o in outcomes
    ] == theme["outcomes"]


class TestACatalogueThatContradictsItself:
    def test_a_pointer_that_holds_no_colour(self):
        rule = contrast.parse_rules(
            [
                {
                    "id": "x",
                    "foreground": "/colors/nowhere",
                    "background": "#ffffff",
                    "min": 4.5,
                    "severity": "error",
                    "label": LABEL,
                }
            ]
        )

        with pytest.raises(contrast.ContrastCatalogueError):
            contrast.evaluate(rule, FIXTURE["themes"][0]["settings"])

    @pytest.mark.parametrize(
        "rule",
        [
            {"id": "Bad", "foreground": "#000000", "background": "#ffffff"},
            {"id": "x", "foreground": "red", "background": "#ffffff"},
            {
                "id": "x",
                "foreground": "#000000",
                "background": "#ffffff",
                "min": 0,
            },
            {
                "id": "x",
                "foreground": "#000000",
                "background": "#ffffff",
                "min": 22,
            },
            {
                "id": "x",
                "foreground": "#000000",
                "background": "#ffffff",
                "severity": "fatal",
            },
        ],
    )
    def test_a_malformed_rule_is_refused_when_the_catalogue_is_read(self, rule):
        with pytest.raises(ValueError):
            contrast.parse_rules(
                [{"min": 4.5, "severity": "error", "label": LABEL, **rule}]
            )

    @pytest.mark.parametrize(
        "label",
        [
            None,
            {"el": "Κείμενο, φωτεινό"},
            {"el": "Κείμενο, φωτεινό", "en": "  "},
            {"el": 3, "en": "Text, light"},
        ],
        ids=["none", "a language missing", "a blank name", "not text"],
    )
    def test_a_rule_not_named_in_every_language_is_refused(self, label):
        rule = {
            "id": "x",
            "foreground": "#000000",
            "background": "#ffffff",
            "min": 4.5,
            "severity": "error",
            "label": label,
        }

        with pytest.raises((ValueError, KeyError, AttributeError)):
            contrast.parse_rules([rule])

    def test_two_rules_with_one_id(self):
        rule = {
            "id": "x",
            "foreground": "#000000",
            "background": "#ffffff",
            "min": 4.5,
            "severity": "error",
            "label": LABEL,
        }

        with pytest.raises(ValueError):
            contrast.parse_rules([rule, rule])


class TestARuleIsNamedByTheCatalogue:
    def test_its_name_in_every_language_and_nothing_the_editor_keeps(self):
        (rule,) = contrast.parse_rules(
            [
                {
                    "id": "body-text-light",
                    "foreground": "#000000",
                    "background": "#ffffff",
                    "min": 4.5,
                    "severity": "error",
                    "label": {**LABEL, "de": "Text, hell"},
                    "fix": {"el": "Αλλάζει.", "en": "Changes it."},
                }
            ]
        )

        assert rule.label == LABEL

    def test_every_rule_of_the_shared_cases_is_named(self):
        assert all(set(rule.label) == {"el", "en"} for rule in RULES)


class TestTheTextOnASolidColour:
    """The storefront's ``readableTextOn`` and ``hoverOf``; the expected
    values are what its own code answers."""

    @pytest.mark.parametrize(
        ("fill", "text"),
        [
            ("#2563eb", "#ffffff"),
            ("#facc15", "#171717"),
            ("#7f8a6c", "#171717"),
            # Neither white (4.17:1) nor ink (4.30:1) reads.
            ("#b3694b", "#000000"),
        ],
    )
    def test_white_then_ink_then_black(self, fill, text):
        assert contrast.text_on(fill) == text

    def test_the_designs_own_text_stays_where_it_reads(self):
        assert contrast.text_on("#97b7ff", own="#333333") == "#333333"
        assert contrast.text_on("#7f8a6c", own="#333333") == "#171717"

    def test_it_reads_on_every_colour(self):
        steps = [f"{value:02x}" for value in range(0, 256, 15)]
        fills = [f"#{r}{g}{b}" for r in steps for g in steps for b in steps]

        assert [
            fill
            for fill in fills
            if contrast.ratio(contrast.text_on(fill), fill) < 4.5
        ] == []

    @pytest.mark.parametrize(
        ("fill", "label", "own", "hover"),
        [
            # The label reads on it and the change shows: the design's own.
            ("#2563eb", "#ffffff", "#1e40af", "#1e40af"),
            # Ink does not read on the sage's 700: lighter instead.
            ("#7f8a6c", "#171717", "#676d58", "#929c82"),
            # The own hover is the colour itself: away from white.
            ("#2563eb", "#ffffff", "#2563eb", "#1f54c8"),
            # No room left away from the label: toward it.
            ("#000000", "#ffffff", "#000000", "#262626"),
        ],
    )
    def test_the_hover(self, fill, label, own, hover):
        assert contrast.hover_of(fill, label, own) == hover

    @pytest.mark.parametrize(
        ("color", "ground", "text"),
        [
            # It reads: it stays.
            ("#2563eb", "#f9fafb", "#2563eb"),
            # Darker on a light ground, lighter on a dark one.
            ("#7f8a6c", "#f9fafb", "#666e56"),
            ("#facc15", "#f9fafb", "#8a700c"),
            ("#0f766e", "#1f2937", "#509b95"),
        ],
    )
    def test_a_colour_as_text(self, color, ground, text):
        assert contrast.as_text(color, ground) == text
