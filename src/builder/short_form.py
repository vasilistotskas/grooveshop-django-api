"""The short form of the storefront's catalogue, written out in full.

A catalogue in the short form writes a shape that many settings share once,
under ``$defs``, and names it (``{"$ref": "#/$defs/<name>"}``); and it names a
long list of block types once, under ``childGroups``, and writes ``@<name>``
in a block's ``children.allowed``. :func:`full_blocks` gives the blocks with
both written out, so everything that reads a block (its validator, the
pointers of its rich text) reads one form.

A name that stands for nothing is a catalogue bug, refused when the catalogue
is read (``ValueError``): a setting whose shape is unknown would be saved
unchecked.
"""

from __future__ import annotations

from typing import Any

DEFS = "$defs"
CHILD_GROUPS = "childGroups"
REF = "$ref"
REF_PREFIX = f"#/{DEFS}/"
GROUP_PREFIX = "@"

#: The keywords of a schema that hold a schema, a list of them, or a map to
#: them: where the storefront may name a shape.
_ONE = ("items", "additionalProperties", "propertyNames")
_LIST = ("anyOf", "oneOf", "allOf")
_MAP = "properties"


def full_blocks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The blocks of the catalogue *payload* with every shape and every group
    written out. *payload* is left as it is."""
    # Neither key: the long form, which the storefront that serves when this
    # release goes live still answers. Once the short form is the only one
    # served, both are read as required keys (docs/builder/documents.md).
    if (DEFS in payload) != (CHILD_GROUPS in payload):
        raise ValueError(f"{DEFS} and {CHILD_GROUPS} go together")
    shapes = dict(payload.get(DEFS, {}))
    if nested := sorted(name for name in shapes if _names(shapes[name])):
        raise ValueError(f"shapes that name another shape: {nested}")
    types = {raw["type"] for raw in payload["blocks"]}
    groups = {
        name: _group(name, members, types)
        for name, members in payload.get(CHILD_GROUPS, {}).items()
    }
    return [_full_block(raw, shapes, groups) for raw in payload["blocks"]]


def full_schema(schema: Any, shapes: dict[str, Any]) -> Any:
    """*schema* with each ``$ref`` replaced by the shape it names."""
    if not isinstance(schema, dict):
        return schema
    if REF in schema:
        return _shape(schema, shapes)
    full: dict[str, Any] = {}
    for keyword, value in schema.items():
        if keyword == _MAP:
            full[keyword] = {
                name: full_schema(sub, shapes) for name, sub in value.items()
            }
        elif keyword in _ONE:
            full[keyword] = full_schema(value, shapes)
        elif keyword in _LIST:
            full[keyword] = [full_schema(sub, shapes) for sub in value]
        elif _names(value):
            raise ValueError(f"{REF} under {keyword}")
        else:
            full[keyword] = value
    return full


def _shape(schema: dict[str, Any], shapes: dict[str, Any]) -> Any:
    ref = schema[REF]
    if len(schema) != 1 or not isinstance(ref, str):
        raise ValueError(f"{REF} stands alone, as a string")
    name = ref.removeprefix(REF_PREFIX)
    if name == ref or name not in shapes:
        raise ValueError(f"no shape is called {ref}")
    return shapes[name]


def _names(value: Any) -> bool:
    """Whether *value* holds a ``$ref`` anywhere."""
    if isinstance(value, dict):
        return REF in value or any(map(_names, value.values()))
    return isinstance(value, list) and any(map(_names, value))


def _group(name: str, members: Any, types: set[str]) -> list[str]:
    if not isinstance(members, list):
        raise TypeError(f"the group {name} must be a list")
    if unknown := [member for member in members if member not in types]:
        raise ValueError(f"the group {name} names no block: {unknown}")
    return members


def _full_block(
    raw: dict[str, Any], shapes: dict[str, Any], groups: dict[str, list[str]]
) -> dict[str, Any]:
    block = {**raw, "schema": full_schema(raw["schema"], shapes)}
    children = raw.get("children") or {}
    if allowed := children.get("allowed"):
        block["children"] = {
            **children,
            "allowed": [
                type_name
                for entry in allowed
                for type_name in _types(entry, groups)
            ],
        }
    return block


def _types(entry: str, groups: dict[str, list[str]]) -> list[str]:
    if not entry.startswith(GROUP_PREFIX):
        return [entry]
    name = entry.removeprefix(GROUP_PREFIX)
    if name not in groups:
        raise ValueError(f"no group is called {entry}")
    return groups[name]
