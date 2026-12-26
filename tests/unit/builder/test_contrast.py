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


# A side the page draws mixed, ``color-mix(in <space>, ...)``: the storefront
# computes the same vectors, and Django must mix to the same byte.
@pytest.mark.parametrize(
    "case", FIXTURE["mixes"], ids=[c["why"] for c in FIXTURE["mixes"]]
)
def test_a_mix_as_the_page_draws_it(case):
    space = case.get("space", "oklab")
    mix = {"oklab": contrast.mix_oklab, "srgb": contrast.mix_srgb}[space]
    mixed = mix(case["mix"], case["toward"], case["percent"])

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

    def test_names_oklab_explicitly_with_the_same_result_as_default(self):
        (rule,) = contrast.parse_rules(
            [
                {
                    **self.RULE,
                    "foreground": {**self.RULE["foreground"], "space": "oklab"},
                }
            ]
        )

        (outcome,) = contrast.evaluate(
            [rule], {"colors": {"dark": {"accent": "#ff3cc3"}}}
        )

        assert rule.foreground == contrast.Mix(
            mix="/colors/dark/accent",
            toward="#ffffff",
            percent=20.0,
            space="oklab",
        )
        assert contrast.format_ratio(outcome.ratio) == "3.81"

    @pytest.mark.parametrize(
        ("first", "second", "percent", "mixed", "against", "ratio"),
        [
            ("#69b7cc", "#a1a1a1", 30, "#7ab0bf", "#3f3f46", "4.37"),
            ("#0e0e10", "#a1a1a1", 12, "#202021", "#f4f4f5", "14.81"),
            ("#0000ff", "#ffffff", 20, "#3333ff", "#000000", "3.06"),
            ("#000000", "#010101", 50, "#010101", "#ffffff", "20.87"),
            ("#7c3aed", "#ffffff", 0, "#7c3aed", "#ffffff", "5.70"),
            ("#7c3aed", "#000000", 100, "#000000", "#ffffff", "21.00"),
        ],
        ids=[
            "soft tint light",
            "soft tint dark",
            "pure blue toward white",
            "half-up rounding",
            "0 percent",
            "100 percent",
        ],
    )
    def test_mixes_in_srgb_when_named(
        self, first, second, percent, mixed, against, ratio
    ):
        assert contrast.mix_srgb(first, second, percent) == mixed
        (rule,) = contrast.parse_rules(
            [
                {
                    **self.RULE,
                    "foreground": against,
                    "background": {
                        "mix": first,
                        "toward": second,
                        "percent": percent,
                        "space": "srgb",
                    },
                }
            ]
        )

        (outcome,) = contrast.evaluate([rule], {})

        assert contrast.color_of(rule.background, {}) == mixed
        assert contrast.format_ratio(outcome.ratio) == ratio

    def test_soft_tint_in_srgb_differs_from_oklab_and_reads_optional_ground(
        self,
    ):
        ground = {"pointer": "/colors/light/ground", "fallback": "#ffffff"}
        base_mix = {
            "mix": ground,
            "toward": "/colors/light/primary/scale/400",
            "percent": 30,
        }
        (srgb_rule, oklab_rule) = contrast.parse_rules(
            [
                {
                    **self.RULE,
                    "id": "soft-tint-srgb",
                    "foreground": "/colors/light/neutral/scale/700",
                    "background": {**base_mix, "space": "srgb"},
                },
                {
                    **self.RULE,
                    "id": "soft-tint-oklab",
                    "foreground": "/colors/light/neutral/scale/700",
                    "background": {**base_mix, "space": "oklab"},
                },
            ]
        )
        theme = {
            "colors": {
                "light": {
                    "ground": "#69b7cc",
                    "primary": {"scale": {"400": "#a1a1a1"}},
                    "neutral": {"scale": {"700": "#3f3f46"}},
                }
            }
        }

        srgb_out, oklab_out = contrast.evaluate([srgb_rule, oklab_rule], theme)

        assert contrast.color_of(srgb_rule.background, theme) == "#7ab0bf"
        assert contrast.format_ratio(srgb_out.ratio) == "4.37"
        assert not srgb_out.passed
        assert contrast.color_of(oklab_rule.background, theme) == "#7db1bf"
        assert contrast.format_ratio(oklab_out.ratio) == "4.43"
        assert srgb_rule.path == "/colors/light/neutral/scale/700"

    @pytest.mark.parametrize(
        "foreground",
        [
            {"mix": "red", "toward": "#ffffff", "percent": 20},
            {"mix": "/colors/dark/accent", "toward": "#ffffff", "percent": 120},
            {"mix": "/colors/dark/accent", "toward": "#ffffff", "percent": -1},
            {"mix": "/colors/dark/accent", "percent": 20},
            {
                "mix": "/colors/dark/accent",
                "toward": "#ffffff",
                "percent": 20,
                "space": "lab",
            },
            {
                "mix": "/colors/dark/accent",
                "toward": "#ffffff",
                "percent": 20,
                "space": "SRGB",
            },
            {
                "mix": "/colors/dark/accent",
                "toward": "#ffffff",
                "percent": 20,
                "space": None,
            },
            {
                "mix": "/colors/dark/accent",
                "toward": "#ffffff",
                "percent": 20,
                "space": "",
            },
            {
                "mix": "/colors/dark/accent",
                "toward": "#ffffff",
                "percent": 20,
                "extra": "srgb",
            },
        ],
        ids=[
            "not a colour",
            "past 100%",
            "below 0%",
            "nothing to mix toward",
            "unknown space",
            "uppercase space",
            "null space",
            "empty space",
            "unknown key",
        ],
    )
    def test_a_malformed_mix_is_refused_when_the_catalogue_is_read(
        self, foreground
    ):
        with pytest.raises((ValueError, KeyError)):
            contrast.parse_rules([{**self.RULE, "foreground": foreground}])


@pytest.mark.parametrize(
    "case", FIXTURE["optional"], ids=[c["why"] for c in FIXTURE["optional"]]
)
def test_a_colour_the_theme_may_leave_unset(case):
    (rule,) = contrast.parse_rules(
        [
            {
                "id": "optional",
                "foreground": case["foreground"],
                "background": case["background"],
                "min": 4.5,
                "severity": "error",
                "label": LABEL,
            }
        ]
    )
    (outcome,) = contrast.evaluate([rule], case["settings"])

    assert (
        contrast.color_of(rule.foreground, case["settings"]),
        contrast.format_ratio(outcome.ratio),
        rule.path,
    ) == (case["color"], case["ratio"], case["path"])


class TestAColourTheThemeMayLeaveUnset:
    """``{pointer, fallback}``: the theme's colour, or what the store's
    design paints without one (a band's ground and its ink)."""

    GROUND = {"pointer": "/colors/light/ground", "fallback": "#f7f7f5"}

    def outcome(self, settings, **sides):
        (rule,) = contrast.parse_rules(
            [
                {
                    "id": "ground-text-light",
                    "foreground": self.GROUND,
                    "background": "#17171a",
                    "min": 4.5,
                    "severity": "error",
                    "label": LABEL,
                    **sides,
                }
            ]
        )
        (outcome,) = contrast.evaluate([rule], settings)
        return contrast.format_ratio(outcome.ratio), outcome.passed, rule.path

    @pytest.mark.parametrize(
        ("light", "ratio", "passed"),
        [
            ({}, "16.68", True),
            ({"ground": "#f2f3ec"}, "16.02", True),
            ({"ground": "#5a5a5a"}, "2.59", False),
        ],
        ids=["unset, as the design paints it", "set", "set too dark"],
    )
    def test_is_the_themes_where_it_holds_one(self, light, ratio, passed):
        assert self.outcome({"colors": {"light": light}}) == (
            ratio,
            passed,
            "/colors/light/ground",
        )

    def test_is_unset_where_its_whole_scheme_is(self):
        assert self.outcome({})[0] == "16.68"

    def test_falls_back_to_another_colour_of_the_theme(self):
        ground = {
            "pointer": "/colors/dark/ground",
            "fallback": "/colors/dark/neutral/scale/900",
        }
        settings = {
            "colors": {"dark": {"neutral": {"scale": {"900": "#5a5a5a"}}}}
        }

        assert self.outcome(settings, foreground=ground) == (
            "2.59",
            False,
            "/colors/dark/ground",
        )

    def test_is_mixed_as_any_colour_is(self):
        mix = {"mix": self.GROUND, "toward": "#000000", "percent": 50}
        drawn = contrast.mix_oklab("#f7f7f5", "#000000", 50)

        got = self.outcome({}, foreground=mix, background="#ffffff")

        assert got[0] == contrast.format_ratio(contrast.ratio(drawn, "#ffffff"))
        assert got[2] == "/colors/light/ground"

    @pytest.mark.parametrize(
        "value", [None, "", "paper", 3, {"source": "#f2f3ec"}]
    )
    def test_a_value_that_is_no_colour_is_not_an_unset_one(self, value):
        with pytest.raises(contrast.ContrastCatalogueError):
            self.outcome({"colors": {"light": {"ground": value}}})

    def test_a_fallback_that_holds_no_colour_is_a_catalogue_bug(self):
        ground = {"pointer": "/colors/light/ground", "fallback": "/nowhere"}

        with pytest.raises(contrast.ContrastCatalogueError):
            self.outcome({}, foreground=ground)

    @pytest.mark.parametrize(
        "ground",
        [
            {"pointer": "/colors/light/ground"},
            {"fallback": "#f7f7f5"},
            {"pointer": "#f2f3ec", "fallback": "#f7f7f5"},
            {"pointer": "/colors/light/ground", "fallback": "paper"},
            {"pointer": "/colors/light/ground", "fallback": None},
            {
                "pointer": "/colors/light/ground",
                "fallback": {"pointer": "/a", "fallback": "#f7f7f5"},
            },
            {
                "pointer": "/colors/light/ground",
                "fallback": "#f7f7f5",
                "percent": 20,
            },
        ],
        ids=[
            "no fallback",
            "no pointer",
            "a literal for a pointer",
            "a fallback that is no colour",
            "an empty fallback",
            "a fallback of a fallback",
            "a key of a mix",
        ],
    )
    def test_a_malformed_one_is_refused_when_the_catalogue_is_read(
        self, ground
    ):
        with pytest.raises(ValueError):
            self.outcome({}, foreground=ground)
        with pytest.raises(ValueError):
            self.outcome(
                {},
                foreground={"mix": ground, "toward": "#000000", "percent": 5},
            )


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
