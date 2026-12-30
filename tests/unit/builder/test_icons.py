"""An icon setting (``format: "builder-icon"``) holds a name the catalogue's
``iconSets`` lists, or one the page held before."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from typing import Any, Protocol, runtime_checkable

import pytest
from django.utils import translation
from jsonschema import FormatChecker

from builder import pointers
from builder.icons import ICON_FORMAT, UnknownIcon
from builder.stored import Kept, held_icons, kept_of
from builder.storefront import (
    PINNED_CATALOGUES,
    Catalogue,
    parse_catalogue,
    pinned_catalogue,
)
from builder.validation import validate_document
from core.storefront import StorefrontUnavailable
from tests.utils.builder import (
    HASH,
    PAGE_ADDRESS,
    TEXT,
    _schema,
    default_icons,
    document,
    section,
)
from tests.utils.builder_validation import NOTHING, codes


@runtime_checkable
class _HasFormatChecker(Protocol):
    format_checker: FormatChecker | None


ICON = {
    "type": "string",
    "maxLength": 64,
    "pattern": "^i-(?:fa6-solid|lucide)-[a-z0-9]+(?:-[a-z0-9]+)*$",
    "format": ICON_FORMAT,
}

ICON_SETS = {
    "fa6-solid": ["robot"],
    "lucide": [
        "check-2",
        "shopping-bag",
        "shopping-basket",
        "shopping-cart",
        "shopping-cart-off",
        "zap",
    ],
}

WHERE = "/sections/a/settings/icon"


def _payload(**changes: Any) -> dict[str, Any]:
    badge = {
        "type": "badge",
        "version": 1,
        "schema": _schema(
            icon=ICON,
            label=TEXT,
            avatar={"type": "object", "properties": {"icon": ICON}},
        ),
        "translatable": ["/label"],
        "linkRefs": [],
        "kinds": ["section"],
    }
    return {
        "hash": HASH,
        "icons": default_icons(),
        "iconSets": ICON_SETS,
        "blocks": [badge],
        "documentKinds": {
            "page": {"schema": _schema(icon=ICON), "linkRefs": []}
        },
        "templates": ["home"],
        **PAGE_ADDRESS,
        **changes,
    }


CATALOGUE = parse_catalogue(_payload())


def _badge(**settings: Any) -> dict[str, Any]:
    return document(("a", section("badge@1", settings)))


def _issues(
    data: dict[str, Any],
    *,
    i18n: dict[str, Any] | None = None,
    kept: Kept = NOTHING,
    catalogue: Catalogue = CATALOGUE,
):
    return validate_document(
        key="page:x",
        data=data,
        i18n=i18n or {},
        catalogue=catalogue,
        feature_on=lambda _name: True,
        kept=kept,
    )[0]


class TestAName:
    @pytest.mark.parametrize("name", ["i-lucide-zap", "i-fa6-solid-robot"])
    def test_of_a_set_is_accepted(self, name):
        assert _issues(_badge(icon=name)) == []

    @pytest.mark.parametrize(
        "name",
        [
            "i-lucide-no-such",
            "i-lucide-zap\n",
            # A name of another set only.
            "i-lucide-robot",
        ],
    )
    def test_no_set_has_is_refused_once_at_its_setting(self, name):
        issues = _issues(_badge(icon=name))

        assert [(i.path, i.code, i.params) for i in issues] == [
            (WHERE, "unknown_icon", {"icon": name})
        ]

    @pytest.mark.parametrize("name", ["zap", "i-lucide-" + "a" * 60, 5])
    def test_without_the_shape_of_one_is_the_schemas_problem(self, name):
        """It is said once, and no text but a name's enters the sentence."""
        issues = _issues(_badge(icon=name))

        assert [(i.path, i.code) for i in issues] == [
            (WHERE, "invalid_settings")
        ]

    def test_is_checked_inside_an_object_and_at_the_root(self):
        page = _badge(avatar={"icon": "i-lucide-no-such"})
        page["settings"] = {"icon": "i-lucide-nor-this"}

        assert codes(_issues(page)) == {
            "/settings/icon": "unknown_icon",
            "/sections/a/settings/avatar/icon": "unknown_icon",
        }


class TestTheSentence:
    @pytest.fixture(autouse=True)
    def _in_english(self):
        with translation.override("en"):
            yield

    def test_names_the_icon_and_the_nearest_ones(self):
        (issue,) = _issues(_badge(icon="i-lucide-shopping-cart-full"))

        assert issue.message == (
            'There is no icon called "i-lucide-shopping-cart-full". '
            "Close names: i-lucide-shopping-cart, i-lucide-shopping-cart-off, "
            "i-lucide-shopping-bag, i-lucide-shopping-basket."
        )

    @pytest.mark.parametrize("name", ["i-lucide-gear", "i-lucide-gear-2"])
    def test_suggests_nothing_that_shares_no_word(self, name):
        (issue,) = _issues(_badge(icon=name))

        assert issue.message == f'There is no icon called "{name}".'

    def test_shows_a_line_break_after_the_name(self):
        (issue,) = _issues(_badge(icon="i-lucide-zap\n"))

        assert issue.message == (
            'There is no icon called "i-lucide-zap\\n". '
            "Close names: i-lucide-zap."
        )

    def test_is_in_greek_too(self):
        with translation.override("el"):
            (near,) = _issues(_badge(icon="i-lucide-zap-fast"))
            (alone,) = _issues(_badge(icon="i-lucide-gear"))

        assert near.message == (
            'Δεν υπάρχει εικονίδιο με όνομα "i-lucide-zap-fast". '
            "Παρόμοια ονόματα: i-lucide-zap."
        )
        assert alone.message == (
            'Δεν υπάρχει εικονίδιο με όνομα "i-lucide-gear".'
        )

    def test_suggests_five_names_of_the_real_set(self):
        error = UnknownIcon("i-lucide-arrow-sideways", _real_words())

        assert len(error.near()) == 5


class TestWhatThePageHeld:
    GONE = "i-lucide-gone"

    def test_stays_when_something_else_changes(self):
        stored = _badge(icon=self.GONE, label="Old")

        assert (
            _issues(
                _badge(icon=self.GONE, label="New"),
                i18n={"en": {"a": {"/label": "New"}}},
                kept=kept_of(stored),
            )
            == []
        )

    def test_stays_when_its_block_moves_or_changes_version(self):
        stored = document(
            ("b", section("old@7", {"marks": [{"icon": self.GONE}]}))
        )

        assert _issues(_badge(icon=self.GONE), kept=kept_of(stored)) == []

    def test_lets_no_other_name_in(self):
        stored = _badge(icon=self.GONE)

        assert codes(
            _issues(_badge(icon="i-lucide-no-such"), kept=kept_of(stored))
        ) == {WHERE: "unknown_icon"}

    def test_is_every_icon_name_of_the_document(self):
        stored = _badge(icon="i-lucide-zap\n", label="i am text")
        stored["settings"] = {"icon": self.GONE}

        assert held_icons(stored) == {"i-lucide-zap\n", self.GONE}
        assert held_icons(None) == frozenset()


class TestTheCatalogue:
    def test_without_the_sets_checks_no_name(self):
        """A storefront rolled back to before the key."""
        body = _payload()
        del body["iconSets"]

        assert (
            _issues(
                _badge(icon="i-lucide-no-such"), catalogue=parse_catalogue(body)
            )
            == []
        )

    def test_reading_one_leaves_the_next_one_alone(self):
        parse_catalogue(_payload(iconSets={"lucide": ["other"]}))

        assert _issues(_badge(icon="i-lucide-zap")) == []

    @pytest.mark.parametrize(
        "icon_sets",
        [
            ["zap"],
            {"lucide": "zap"},
            {"lucide": [1]},
            {"lucide": [""]},
            {"lucide": {"zap": {}}},
        ],
    )
    def test_with_sets_of_another_shape_is_refused(self, icon_sets):
        with pytest.raises(StorefrontUnavailable):
            parse_catalogue(_payload(iconSets=icon_sets))


def _body(design: str) -> dict[str, Any]:
    return json.loads(
        (PINNED_CATALOGUES / f"{design}.json").read_text(encoding="utf-8")
    )


def _real_words() -> dict[str, list[str]]:
    words: dict[str, list[str]] = {}
    for name in _body("default")["iconSets"]["lucide"]:
        for word in name.split("-"):
            words.setdefault(word, []).append(f"i-lucide-{name}")
    return words


def _marked(schema: Any, path: pointers.Path = ()) -> Iterator[pointers.Path]:
    """Where in *schema* the format stands, as the path of the setting. A
    combinator is left in the path: no setting is there."""
    if isinstance(schema, list):
        for index, sub in enumerate(schema):
            yield from _marked(sub, (*path, index))
    if not isinstance(schema, dict):
        return
    if schema.get("format") == ICON_FORMAT:
        yield path
    for keyword, value in schema.items():
        if keyword == "properties":
            for name, sub in value.items():
                yield from _marked(sub, (*path, name))
        else:
            yield from _marked(value, (*path, keyword))


@pytest.mark.parametrize("design", ["default", "webside"])
class TestThePinnedCatalogue:
    def test_every_icon_setting_is_checked_at_its_own_place(self, design):
        """A setting the check cannot name (inside an ``anyOf``) would be
        refused as something else, and a stored name in it not kept."""
        checked = 0
        for block in pinned_catalogue(design).blocks:
            for path in _marked(block.schema):
                settings_: Any = "i-lucide-no-such"
                for part in reversed(path):
                    settings_ = {part: settings_}
                refused = [
                    tuple(error.absolute_path)
                    for error in block.validator.iter_errors(settings_)
                    if isinstance(error.cause, UnknownIcon)
                ]
                assert refused == [path], block.type
                checked += 1
        assert checked > 0

    def test_every_icon_it_names_itself_exists(self, design):
        """Its defaults, presets, default pages and its own ``icons``, which
        an upgrade writes from: each is saved by a store that chose nothing."""
        body = copy.deepcopy(_body(design))
        validator = pinned_catalogue(design).blocks[0].validator
        assert isinstance(validator, _HasFormatChecker)
        checker = validator.format_checker
        assert checker is not None
        del body["iconSets"]

        named = held_icons(body)

        assert {icon["name"] for icon in body["icons"]} <= named
        assert {n for n in named if not checker.conforms(n, ICON_FORMAT)} == (
            set()
        )
