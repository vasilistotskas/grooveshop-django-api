"""WCAG 2.2 contrast between two colours of a theme, and the catalogue's rules.

The storefront's catalogue declares, for the theme document, the pairs of
colours that must keep a contrast (``documentKinds.theme.contrast``):

    {id, foreground, background, min, severity, label}

Each side is an RFC 6901 pointer into the theme's root settings
(``/colors/light/neutral/scale/700``), a literal ``#RRGGBB``, or a colour as
the page draws it mixed, ``{mix, toward, percent}`` with an optional
``space`` (``"oklab"``, the default, or ``"srgb"``): CSS ``color-mix(in
<space>, <mix>, <toward> <percent>%)`` of two such colours (the dark accent
as text in OKLab, the soft tint in sRGB), which :func:`mix_oklab` and
:func:`mix_srgb` compute as the storefront's ``mixOklab`` and ``mixToward``
do. A colour the theme may leave unset is ``{pointer, fallback}``, alone or
in a mix: the colour at the pointer, or, where the theme holds none, the
``fallback`` (a pointer or a literal), what the store's design paints then. A
rule of
severity ``error`` blocks a publish (``insufficient_contrast``); a ``warning``
is the editor's to show. A save is never refused for contrast. ``label`` is
what the rule is called, in every language of ``settings.LANGUAGES``
(``{"el": ..., "en": ...}``): the storefront's catalogue is the one place a
rule is named, and a refused publish names it so. Other keys of a rule (the
editor's ``fix``) are not Django's and are not read.

The ratio is the unrounded WCAG 2.2 one, compared with ``min``; the storefront
computes the same function (``shared/utils/contrast.ts``) and both run
``tests/fixtures/builder/contrast-cases.json``, copied and pinned, its
``mixes`` holding the mixed colours both compute. The rules read colours the
theme STORES (its scales are stored, not derived); the one derived colour is
a mix, the stylesheet's own.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from django.conf import settings

from builder import pointers

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
RULE_ID = re.compile(r"^[a-z][a-z0-9-]*$")
SEVERITIES = ("error", "warning")
MixSpace = Literal["oklab", "srgb"]
_MIX_KEYS = frozenset({"mix", "toward", "percent", "space"})
#: Where a rule is reported when neither of its sides is a pointer.
DOCUMENT_SETTINGS = "/settings"


class ContrastCatalogueError(ValueError):
    """The catalogue's rule cannot be evaluated: a pointer that holds no
    colour is a contradictory catalogue, never a theme to pass."""


@dataclass(frozen=True, slots=True)
class OptionalColour:
    """A colour the theme may leave unset: the one at ``pointer``, else
    ``fallback``, what the design paints without it."""

    pointer: str
    fallback: str


#: A colour a rule names: a pointer, a literal ``#RRGGBB``, or an optional one.
Colour = str | OptionalColour


@dataclass(frozen=True, slots=True)
class Mix:
    """``color-mix(in <space>, <mix>, <toward> <percent>%)``."""

    mix: Colour
    toward: Colour
    percent: float
    space: MixSpace = "oklab"

    @property
    def pointer(self) -> str | None:
        """The pointer it reads: its colour's, else what it mixes toward."""
        return _pointer_of(self.mix) or _pointer_of(self.toward)


#: One side of a rule: a colour, or a mix of two.
Side = Colour | Mix


def _pointer_of(side: Side) -> str | None:
    if isinstance(side, (Mix, OptionalColour)):
        return side.pointer
    return side if side.startswith("/") else None


@dataclass(frozen=True, slots=True)
class Rule:
    id: str
    foreground: Side
    background: Side
    min: float
    severity: str
    #: What the rule is called, by language code.
    label: dict[str, str] = field(hash=False)

    @property
    def path(self) -> str:
        """The pointer the foreground reads (a mix reads the colour it
        mixes), else the background's, else ``/settings``."""
        return (
            _pointer_of(self.foreground)
            or _pointer_of(self.background)
            or DOCUMENT_SETTINGS
        )


@dataclass(frozen=True, slots=True)
class Outcome:
    rule: Rule
    ratio: float

    @property
    def passed(self) -> bool:
        return self.ratio >= self.rule.min


def _parse_label(raw: Any) -> dict[str, str]:
    """A rule's name in every language Django speaks; one missing or blank
    is a catalogue that cannot name the rule, refused when it is read."""
    label = {code: raw.get(code) for code, _name in settings.LANGUAGES}
    if not all(
        isinstance(text, str) and text.strip() for text in label.values()
    ):
        raise ValueError("a contrast rule is not named in every language")
    return label


def _is_colour(raw: Any) -> bool:
    return isinstance(raw, str) and bool(raw.startswith("/") or HEX.match(raw))


def _parse_colour(raw: Any) -> Colour:
    """A pointer, a ``#RRGGBB`` or an optional colour; anything else is a
    malformed rule."""
    if _is_colour(raw):
        return raw
    if (
        isinstance(raw, dict)
        and set(raw) == {"pointer", "fallback"}
        and _is_colour(raw["pointer"])
        and raw["pointer"].startswith("/")
        and _is_colour(raw["fallback"])
    ):
        return OptionalColour(pointer=raw["pointer"], fallback=raw["fallback"])
    raise ValueError(f"invalid contrast colour {raw!r}")


def _parse_space(raw: Any) -> MixSpace:
    if raw == "oklab":
        return "oklab"
    if raw == "srgb":
        return "srgb"
    raise ValueError(f"invalid contrast mix space {raw!r}")


def _parse_side(raw: Any) -> Side:
    """A colour or a mix of two; anything else is a malformed rule."""
    if not (isinstance(raw, dict) and "mix" in raw):
        return _parse_colour(raw)
    if not set(raw) <= _MIX_KEYS:
        raise ValueError(f"invalid contrast mix {raw!r}")
    side = Mix(
        mix=_parse_colour(raw["mix"]),
        toward=_parse_colour(raw["toward"]),
        percent=float(raw["percent"]),
        space=_parse_space(raw["space"]) if "space" in raw else "oklab",
    )
    if not 0 <= side.percent <= 100:
        raise ValueError(f"invalid contrast mix {raw!r}")
    return side


def parse_rules(raw: Any) -> tuple[Rule, ...]:
    """The rules of a catalogue's ``contrast`` list; a malformed one is a
    catalogue bug, refused when the catalogue is read."""
    rules: list[Rule] = []
    for item in raw or ():
        rule = Rule(
            id=str(item["id"]),
            foreground=_parse_side(item["foreground"]),
            background=_parse_side(item["background"]),
            min=float(item["min"]),
            severity=str(item["severity"]),
            label=_parse_label(item["label"]),
        )
        if (
            not RULE_ID.match(rule.id)
            or not 1 <= rule.min <= 21
            or rule.severity not in SEVERITIES
            or any(r.id == rule.id for r in rules)
        ):
            raise ValueError(f"invalid contrast rule {rule.id!r}")
        rules.append(rule)
    return tuple(rules)


def _channel(value: int) -> float:
    c = value / 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def luminance(color: str) -> float:
    red, green, blue = (int(color[i : i + 2], 16) for i in (1, 3, 5))
    return (
        0.2126 * _channel(red)
        + 0.7152 * _channel(green)
        + 0.0722 * _channel(blue)
    )


def ratio(foreground: str, background: str) -> float:
    """The WCAG 2.2 contrast ratio, from 1 to 21, unrounded."""
    first, second = luminance(foreground), luminance(background)
    lighter, darker = max(first, second), min(first, second)
    return (lighter + 0.05) / (darker + 0.05)


#: WCAG 2.x's least contrast of normal-size text (SC 1.4.3, level AA).
AA_TEXT_CONTRAST = 4.5
#: The least contrast between a button at rest and under the pointer that
#: still shows as a change.
VISIBLE_HOVER_CONTRAST = 1.1

WHITE = "#ffffff"
#: The platform's near-black, taken before pure black wherever it reads.
INK = "#171717"
BLACK = "#000000"


def reads(text: str, fill: str) -> bool:
    return ratio(text, fill) >= AA_TEXT_CONTRAST


def text_on(fill: str, own: str = WHITE) -> str:
    """The text on a solid *fill*: the design's *own* wherever it reads at
    4.5:1, else white, ink or black, the first that does. One always does:
    white fails only on a fill light enough for black.

    The storefront's rule for its own buttons (``actionPair`` in
    ``shared/theme/compile.ts``, ``readableTextOn`` in
    ``shared/utils/contrast.ts``).
    """
    return next((c for c in (own, WHITE, INK) if reads(c, fill)), BLACK)


def mix_srgb(first: str, second: str, percent: float) -> str:
    """``color-mix(in srgb, <first>, <second> <percent>%)`` of two
    ``#RRGGBB`` colours as ``#rrggbb``: each channel interpolated in sRGB
    and rounded half up to 8 bits, as ``mixToward`` of the storefront's
    ``shared/theme/compile.ts``."""
    return "#" + "".join(
        # Half up, as JavaScript's Math.round.
        f"{math.floor(a * (100 - percent) / 100 + b * percent / 100 + 0.5):02x}"
        for a, b in (
            (int(first[i : i + 2], 16), int(second[i : i + 2], 16))
            for i in (1, 3, 5)
        )
    )


def hover_of(fill: str, label: str, own: str) -> str:
    """A solid *fill* with *label* on it, under the pointer: the design's
    *own* hover where the label still reads on it and the change shows.

    Else the fill moves away from its label, by 15% or as much more as
    shows, or 15% toward it when it has no room left that way (near-black
    under white text). ``hoverOf`` of the storefront's
    ``shared/theme/compile.ts``.
    """

    def shows(hovered: str) -> bool:
        return ratio(fill, hovered) >= VISIBLE_HOVER_CONTRAST

    if shows(own) and reads(label, own):
        return own
    away, toward = (BLACK, WHITE) if luminance(label) > 0.5 else (WHITE, BLACK)
    for percent in range(15, 51):
        if shows(further := mix_srgb(fill, away, percent)):
            return further
    return mix_srgb(fill, toward, 15)


def as_text(color: str, ground: str) -> str:
    """*color* as text on *ground*: itself where it reads at 4.5:1, else
    moved away from the ground, by a fifth or as much more as it takes to
    read. The storefront's ``accentHeadingOn`` (``shared/theme/compile.ts``)
    moves every accent so; here one that reads keeps its look."""
    if reads(color, ground):
        return color
    toward = BLACK if luminance(ground) > 0.5 else WHITE
    return next(
        (
            moved
            for percent in range(20, 100)
            if reads(moved := mix_srgb(color, toward, percent), ground)
        ),
        toward,
    )


# sRGB <-> OKLab as CSS Color 4 defines them, with the matrices of its sample
# code (https://drafts.csswg.org/css-color-4/conversions.js): the storefront's
# ``shared/utils/oklch.ts``, number for number, so both mix to the same byte.
_LINEAR_SRGB_TO_XYZ = (
    (506752 / 1228815, 87881 / 245763, 12673 / 70218),
    (87098 / 409605, 175762 / 245763, 12673 / 175545),
    (7918 / 409605, 87881 / 737289, 1001167 / 1053270),
)
_XYZ_TO_LINEAR_SRGB = (
    (12831 / 3959, -329 / 214, -1974 / 3959),
    (-851781 / 878810, 1648619 / 878810, 36519 / 878810),
    (705 / 12673, -2585 / 12673, 705 / 667),
)
_XYZ_TO_LMS = (
    (0.8190224379967030, 0.3619062600528904, -0.1288737815209879),
    (0.0329836539323885, 0.9292868615863434, 0.0361446663506424),
    (0.0481771893596242, 0.2642395317527308, 0.6335478284694309),
)
_LMS_TO_OKLAB = (
    (0.2104542683093140, 0.7936177747023054, -0.0040720430116193),
    (1.9779985324311684, -2.4285922420485799, 0.4505937096174110),
    (0.0259040424655478, 0.7827717124575296, -0.8086757549230774),
)
_LMS_TO_XYZ = (
    (1.2268798758459243, -0.5578149944602171, 0.2813910456659647),
    (-0.0405757452148008, 1.1122868032803170, -0.0717110580655164),
    (-0.0763729366746601, -0.4214933324022432, 1.5869240198367816),
)
_OKLAB_TO_LMS = (
    (1.0000000000000000, 0.3963377773761749, 0.2158037573099136),
    (1.0000000000000000, -0.1055613458156586, -0.0638541728258133),
    (1.0000000000000000, -0.0894841775298119, -1.2914855480194092),
)

Vector = tuple[float, float, float]
Matrix = tuple[Vector, Vector, Vector]


def _multiply(matrix: Matrix, vector: Vector) -> Vector:
    first, second, third = (
        sum(m * v for m, v in zip(row, vector, strict=True)) for row in matrix
    )
    return first, second, third


def _gamma(channel: float) -> float:
    magnitude = abs(channel)
    if magnitude <= 0.0031308:
        return 12.92 * channel
    return math.copysign(1.055 * magnitude ** (1 / 2.4) - 0.055, channel)


def _oklab(color: str) -> Vector:
    red, green, blue = (_channel(int(color[i : i + 2], 16)) for i in (1, 3, 5))
    xyz = _multiply(_LINEAR_SRGB_TO_XYZ, (red, green, blue))
    first, second, third = (
        math.cbrt(value) for value in _multiply(_XYZ_TO_LMS, xyz)
    )
    return _multiply(_LMS_TO_OKLAB, (first, second, third))


def mix_oklab(first: str, second: str, percent: float) -> str:
    """``color-mix(in oklab, <first>, <second> <percent>%)`` of two
    ``#RRGGBB`` colours as ``#rrggbb``: interpolated in OKLab, clipped to
    sRGB and rounded to 8 bits, as the storefront's ``mixOklab``."""
    share = percent / 100
    one, two = _oklab(first), _oklab(second)
    lightness, green_red, blue_yellow = (
        a * (1 - share) + b * share for a, b in zip(one, two, strict=True)
    )
    lms = _multiply(_OKLAB_TO_LMS, (lightness, green_red, blue_yellow))
    cubed = (lms[0] ** 3, lms[1] ** 3, lms[2] ** 3)
    linear = _multiply(_XYZ_TO_LINEAR_SRGB, _multiply(_LMS_TO_XYZ, cubed))
    return "#" + "".join(
        f"{round(min(1.0, max(0.0, _gamma(c))) * 255):02x}" for c in linear
    )


def format_ratio(value: float) -> str:
    return f"{value:.2f}"


def color_of(side: Side, settings: Any) -> str:
    """The colour a rule's side names (a mix: as the page draws it)."""
    if isinstance(side, Mix):
        mixer = mix_srgb if side.space == "srgb" else mix_oklab
        return mixer(
            color_of(side.mix, settings),
            color_of(side.toward, settings),
            side.percent,
        )
    if isinstance(side, OptionalColour):
        unset = not any(pointers.walk(settings, pointers.parse(side.pointer)))
        return color_of(side.fallback if unset else side.pointer, settings)
    if not side.startswith("/"):
        return side
    found = list(pointers.walk(settings, pointers.parse(side)))
    value = found[0][1] if len(found) == 1 else None
    if not (isinstance(value, str) and HEX.match(value)):
        raise ContrastCatalogueError(f"{side} holds no #RRGGBB colour")
    return value


def evaluate(rules: Sequence[Rule], settings: Any) -> list[Outcome]:
    """Every rule's ratio over the theme's root ``settings``."""
    return [
        Outcome(
            rule,
            ratio(
                color_of(rule.foreground, settings),
                color_of(rule.background, settings),
            ),
        )
        for rule in rules
    ]
