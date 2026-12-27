"""The catalogue's short form (storefront #891): shapes written once under
``$defs``, lists of block types named under ``childGroups``.

``tests/fixtures/builder/catalogue-forms/`` holds one catalogue in both
forms, made by the storefront's own code: webside's with every element of
Nuxt UI, 182 blocks.
"""

from __future__ import annotations

import copy
import json
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from builder.short_form import full_blocks
from builder.stored import Kept
from builder.storefront import Catalogue, parse_catalogue, static_child_id
from builder.validation import validate_document
from core.storefront import StorefrontUnavailable
from tests.utils.builder import HASH, PAGE_ADDRESS, default_icons, document
from tests.utils.builder_validation import codes

FORMS = Path(__file__).parents[2] / "fixtures/builder/catalogue-forms"

SHAPE = {"type": "string", "enum": ["none", "sm"]}


@cache
def form(name: str) -> dict[str, Any]:
    body = json.loads((FORMS / f"{name}.json").read_text(encoding="utf-8"))
    # The two files are from before the key.
    return {**body, "templateAccepts": {}}


@cache
def parsed(name: str) -> Catalogue:
    return parse_catalogue(form(name))


def _comparable(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*blocks* with each ``children.allowed`` as a set: its order says
    nothing, and a group may list its types in another."""
    return [
        {
            **block,
            "children": {
                **block["children"],
                "allowed": frozenset(block["children"]["allowed"]),
            },
        }
        for block in blocks
    ]


class TestTheTwoFormsAreOneCatalogue:
    def test_the_short_form_written_out_is_the_long_one(self):
        short = form("short")

        assert _comparable(full_blocks(short)) == _comparable(
            form("long")["blocks"]
        )

    def test_the_fixture_is_short(self):
        """Without this the test above could compare the long form with
        itself."""
        short = json.dumps(form("short"))

        assert short.count('"$ref"') == 245
        assert '"@element"' in short
        assert '"$ref"' not in json.dumps(form("long"))

    def test_both_are_parsed_into_the_same_blocks(self):
        assert parsed("short").blocks == parsed("long").blocks
        assert parsed("short").hash == parsed("long").hash
        card = parsed("short").get("card")
        assert card is not None
        assert len(card.children_allowed) == 62

    def test_what_the_storefront_answered_is_left_as_it_was(self):
        body = copy.deepcopy(form("short"))

        catalogue = parse_catalogue(body)

        assert body == form("short")
        assert catalogue.payload == form("short")


def _node(cat: Catalogue, name: str, settings: Any = None, **blocks: Any):
    """A node of *name* at its current version holding *blocks*."""
    definition = cat.get(name)
    assert definition is not None
    node = {
        "type": definition.versioned_type,
        "settings": settings or {},
    }
    if blocks:
        node |= {"blocks": blocks, "blockOrder": list(blocks)}
    return node


def _with_parts(cat: Catalogue, name: str, node_id: str, **blocks: Any):
    """:func:`_node` with the fixed parts *name* declares, empty."""
    definition = cat.get(name)
    assert definition is not None
    parts = {
        static_child_id(node_id, slot): _node(cat, part)
        for slot, part in definition.static_children.items()
    }
    return _node(cat, name, None, **blocks, **parts)


def _validate(cat: Catalogue, section: dict[str, Any]):
    return validate_document(
        key="page:x",
        data=document(("s", section)),
        i18n={},
        catalogue=cat,
        feature_on=lambda name: True,
        kept=Kept(),
    )


@pytest.mark.parametrize("name", ["short", "long"])
class TestADocumentIsHeldToBothFormsAlike:
    def _tabs(self, cat: Catalogue, tab: dict[str, Any]) -> dict[str, Any]:
        return _node(
            cat, "free_section", None, t=_with_parts(cat, "tabs", "t", i=tab)
        )

    def test_a_card_in_a_tab_is_accepted(self, name):
        cat = parsed(name)
        tab = _node(cat, "tabs_item", None, c=_with_parts(cat, "card", "c"))

        issues, validated = _validate(cat, self._tabs(cat, tab))

        assert issues == []
        assert validated is not None

    def test_a_block_outside_the_group_is_refused(self, name):
        cat = parsed(name)
        card = _with_parts(cat, "card", "c", f=_node(cat, "input"))
        tab = _node(cat, "tabs_item", None, c=card)

        issues, validated = _validate(cat, self._tabs(cat, tab))

        assert validated is None
        assert codes(issues)[
            "/sections/s/blocks/t/blocks/i/blocks/c/blocks/f/type"
        ] == ("child_not_allowed")

    def test_a_setting_whose_shape_is_shared_is_checked(self, name):
        """``tabs_item.icon`` is a ``$ref`` in the short form."""
        cat = parsed(name)
        tab = _node(cat, "tabs_item", {"icon": "i-no-such-icon"})

        issues, _ = _validate(cat, self._tabs(cat, tab))

        assert codes(issues) == {
            "/sections/s/blocks/t/blocks/i/settings/icon": "invalid_settings"
        }

        tabs_item = cat.get("tabs_item")
        assert tabs_item is not None
        offered = tabs_item.schema["properties"]["icon"]["enum"]
        assert len(offered) == 39
        tab = _node(cat, "tabs_item", {"icon": offered[0]})
        assert _validate(cat, self._tabs(cat, tab))[0] == []


class TestTheLimitsOfADeepPage:
    def _nested(self, levels: int, last: dict[str, Any] | None = None):
        """A free section with containers below it, *levels* in all."""
        cat = parsed("short")
        node = last or _node(cat, "container")
        for level in range(levels - 2, 0, -1):
            node = _node(cat, "container", None, **{f"n{level}": node})
        return _node(cat, "free_section", None, n0=node)

    def _path(self, levels: int) -> str:
        return "/sections/s" + "".join(
            f"/blocks/n{level}" for level in range(levels - 1)
        )

    def test_eight_levels_fit_and_a_ninth_does_not(self):
        cat = parsed("short")

        assert _validate(cat, self._nested(8))[0] == []
        issues, validated = _validate(cat, self._nested(9))

        assert validated is None
        assert codes(issues) == {
            f"{self._path(8)}/blocks": "max_depth_exceeded"
        }

    def test_the_depth_is_the_settings(self, settings):
        settings.BUILDER_MAX_DEPTH = 4

        assert _validate(parsed("short"), self._nested(4))[0] == []
        assert codes(_validate(parsed("short"), self._nested(5))[0]) == {
            f"{self._path(4)}/blocks": "max_depth_exceeded"
        }

    def test_a_node_at_the_bottom_holds_no_more_than_the_others(self):
        cat = parsed("short")

        def full(count: int) -> dict[str, Any]:
            children = {f"c{i}": _node(cat, "separator") for i in range(count)}
            return self._nested(7, _node(cat, "container", None, **children))

        assert _validate(cat, full(50))[0] == []
        assert codes(_validate(cat, full(51))[0]) == {
            f"{self._path(7)}/blocks": "too_many_blocks"
        }

    def test_the_size_limit_holds_at_the_bottom(self, settings):
        settings.BUILDER_MAX_DOCUMENT_BYTES = 1000
        cat = parsed("short")
        children = {f"c{i}": _node(cat, "separator") for i in range(20)}
        page = self._nested(7, _node(cat, "container", None, **children))

        assert codes(_validate(cat, page)[0]) == {"": "document_too_large"}


def _catalogue(**changes: Any) -> dict[str, Any]:
    """A small catalogue in the short form, sound without *changes*."""
    return {
        "hash": HASH,
        "icons": default_icons(),
        "$defs": {"s1": SHAPE},
        "childGroups": {"element": ["box"]},
        "blocks": [_box()],
        **PAGE_ADDRESS,
        **changes,
    }


def _box(
    setting: Any = None, *, allowed: tuple[str, ...] = ("@element",)
) -> dict[str, Any]:
    return {
        "type": "box",
        "version": 1,
        "schema": {
            "type": "object",
            "properties": {"gap": setting or {"$ref": "#/$defs/s1"}},
            "additionalProperties": False,
        },
        "linkRefs": [],
        "children": {"allowed": list(allowed)},
        "kinds": ["block"],
    }


REF = {"$ref": "#/$defs/s1"}


@pytest.mark.parametrize(
    ("setting", "full"),
    [
        (REF, SHAPE),
        ({"items": REF}, {"items": SHAPE}),
        ({"additionalProperties": REF}, {"additionalProperties": SHAPE}),
        ({"propertyNames": REF}, {"propertyNames": SHAPE}),
        ({"properties": {"a": REF}}, {"properties": {"a": SHAPE}}),
        ({"anyOf": [REF, {}]}, {"anyOf": [SHAPE, {}]}),
        ({"oneOf": [REF]}, {"oneOf": [SHAPE]}),
        ({"allOf": [{"items": REF}]}, {"allOf": [{"items": SHAPE}]}),
    ],
    ids=lambda value: next(iter(value)),
)
def test_a_shape_is_written_out_wherever_a_schema_stands(setting, full):
    box = parse_catalogue(_catalogue(blocks=[_box(setting)])).get("box")
    assert box is not None

    assert box.schema["properties"] == {"gap": full}


def test_a_group_and_plain_types_stand_together():
    blocks = [_box(allowed=("@element", "other"))]

    box = parse_catalogue(_catalogue(blocks=blocks)).get("box")
    assert box is not None

    assert box.children_allowed == {"box", "other"}


def test_both_keys_may_be_empty():
    """The storefront's first release in the short form names no group."""
    body = _catalogue(
        **{"$defs": {}, "childGroups": {}},
        blocks=[_box({"type": "string"}, allowed=("box",))],
    )

    box = parse_catalogue(body).get("box")
    assert box is not None
    assert box.children_allowed == {"box"}


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"$defs": {}}, "no shape is called #/$defs/s1"),
        (
            {"blocks": [_box({"$ref": "#/definitions/s1"})]},
            "no shape is called #/definitions/s1",
        ),
        ({"blocks": [_box({"$ref": "s1"})]}, "no shape is called s1"),
        (
            {"blocks": [_box({"$ref": "https://x.test/#/$defs/s1"})]},
            "no shape is called https://x.test/#/$defs/s1",
        ),
        ({"blocks": [_box({**REF, "type": "string"})]}, "$ref stands alone"),
        ({"blocks": [_box({"$ref": 1})]}, "$ref stands alone"),
        ({"blocks": [_box({"not": REF})]}, "$ref under not"),
        ({"$defs": {"s1": {"items": REF}}}, "shapes that name another shape"),
        ({"childGroups": {}}, "no group is called @element"),
        ({"childGroups": {"element": ["gone"]}}, "names no block: ['gone']"),
        (
            {"childGroups": {"element": ["box"], "all": ["@element"]}},
            "names no block: ['@element']",
        ),
        ({"childGroups": {"element": "box"}}, "must be a list"),
        (
            {"documentKinds": {"page": {"schema": REF, "linkRefs": []}}},
            "no shape is called #/$defs/s1",
        ),
    ],
)
def test_a_name_that_stands_for_nothing_is_refused(changes, reason):
    parse_catalogue(_catalogue())  # sound without the change

    with pytest.raises(StorefrontUnavailable) as refusal:
        parse_catalogue(_catalogue(**changes))

    assert reason in str(refusal.value.__cause__)


@pytest.mark.parametrize("key", ["$defs", "childGroups"])
def test_one_key_without_the_other_is_refused(key):
    body = _catalogue(blocks=[_box({"type": "string"}, allowed=())])
    del body[key]

    with pytest.raises(StorefrontUnavailable) as refusal:
        parse_catalogue(body)

    assert "go together" in str(refusal.value.__cause__)


def test_the_long_form_names_nothing():
    """A name in a catalogue that has neither key stands for nothing."""
    body = _catalogue()
    del body["$defs"], body["childGroups"]

    with pytest.raises(StorefrontUnavailable):
        parse_catalogue(body)
