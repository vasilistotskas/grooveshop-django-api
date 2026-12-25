"""What a campaign's message is made of: an ordered list of blocks.

The document (``NewsletterCampaign.content``) is ``{"blocks": [block, ...]}``
and a block ``{"id", "type": "text@1", "settings": {...}, "texts": {"el":
{...}, "en": {...}}}``: what is the same in every language, and what is written
in each. The types are closed (:data:`TYPES`); each has a JSON Schema for its
settings and names its texts. One that changes shape gets a new version and a
data migration.

These are not the page builder's blocks: the storefront owns those and draws
them as Vue components, and a mail needs tables and sizes of its own. The rules
are the same: a versioned type, checked on every write
(``newsletter.models.NewsletterCampaign.save``). ``newsletter.mail`` reads what
a block shows, and ``emails/newsletter/blocks/`` draws it.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core.fields.rich_text import stored_rich_text, validate_rich_text
from core.json_schema import check_schema
from core.utils.rich_text_images import media_name, natural_size_of
from core.utils.sanitize import has_visible_content
from core.validators.url import WebURLValidator
from newsletter.validators import validate_campaign_body
from tenant.storage import TenantFileSystemStorage

#: The products one block can show.
MAX_PRODUCTS = 12
MAX_BLOCKS = 40
_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_VERSIONED = re.compile(r"^([a-z_]+)@(\d+)$")
_LINK: dict[str, Any] = {"type": "string", "maxLength": 500}


@dataclass(frozen=True, slots=True)
class BlockType:
    name: str
    version: int
    title: StrOrPromise
    #: Its settings, as the ``properties`` of a JSON Schema.
    settings: Mapping[str, Any] = field(default_factory=dict)
    #: The longest each of its texts may be, by the text's name. Every one is
    #: needed in a language before the campaign is sent in it.
    texts: Mapping[str, int] = field(default_factory=dict)
    #: The settings it shows nothing without.
    needs: tuple[str, ...] = ()
    #: What a new one starts with.
    starts_with: Mapping[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.name}@{self.version}"

    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["id", "type", "settings", "texts"],
            "properties": {
                "id": {"type": "string"},
                "type": {"const": self.key},
                "settings": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": dict(self.settings),
                },
                "texts": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        code: {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                name: {"type": "string", "maxLength": longest}
                                for name, longest in self.texts.items()
                            },
                        }
                        for code, _name in settings.LANGUAGES
                    }
                    if self.texts
                    else {},
                },
            },
        }


TYPES: dict[str, BlockType] = {
    each.name: each
    for each in (
        BlockType("heading", 1, _("Heading"), texts={"text": 200}),
        BlockType("text", 1, _("Text"), texts={"body": 500_000}),
        BlockType(
            "picture",
            1,
            _("Picture"),
            settings={
                #: A name in the store's media storage, and the size a browser
                #: shows the file at, read when it is saved.
                "image": {"type": "string", "maxLength": 500},
                "width": {"type": "integer", "minimum": 1},
                "height": {"type": "integer", "minimum": 1},
                "url": _LINK,
            },
            texts={"alt": 200},
            needs=("image",),
        ),
        BlockType(
            "button",
            1,
            _("Button"),
            settings={"url": _LINK},
            texts={"label": 80},
            needs=("url",),
        ),
        BlockType(
            "products",
            1,
            _("Products"),
            settings={
                "products": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "uniqueItems": True,
                    "maxItems": MAX_PRODUCTS,
                },
                "per_row": {"enum": [1, 2]},
            },
            needs=("products",),
            starts_with={"products": [], "per_row": 1},
        ),
        BlockType(
            "coupon",
            1,
            _("Coupon"),
            settings={"promotion": {"type": "integer", "minimum": 1}},
            needs=("promotion",),
        ),
        BlockType("line", 1, _("Line")),
    )
}


@dataclass(frozen=True, slots=True)
class Block:
    id: str
    type: BlockType
    settings: Mapping[str, Any]
    texts: Mapping[str, Mapping[str, str]]

    @property
    def is_empty(self) -> bool:
        """Whether a setting it shows nothing without is not chosen yet."""
        return any(not self.settings.get(name) for name in self.type.needs)

    def text(self, name: str, language: str) -> str:
        return self.texts.get(language, {}).get(name, "")

    def lacks_text(self, language: str) -> bool:
        """Whether one of its texts is not written in *language*."""
        return any(
            not has_visible_content(self.text(name, language))
            if name == "body"
            else not self.text(name, language).strip()
            for name in self.type.texts
        )


def empty_content() -> dict[str, Any]:
    return {"blocks": []}


def new_block(
    name: str,
    *,
    settings: Mapping[str, Any] | None = None,
    texts: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """A block as the document holds it."""
    kind = TYPES[name]
    return {
        "id": secrets.token_hex(4),
        "type": kind.key,
        "settings": {**kind.starts_with, **(settings or {})},
        "texts": {code: dict(each) for code, each in (texts or {}).items()},
    }


def blocks_of(content: Mapping[str, Any]) -> list[Block]:
    """The blocks of a saved document, in its order."""
    return [
        Block(
            id=each["id"],
            type=TYPES[each["type"].partition("@")[0]],
            settings=each["settings"],
            texts=each["texts"],
        )
        for each in content["blocks"]
    ]


def products_of(content: Mapping[str, Any]) -> list[int]:
    """The products the document shows, each once, in its order."""
    return list(
        dict.fromkeys(
            pk
            for block in blocks_of(content)
            if block.type.name == "products"
            for pk in block.settings.get("products", [])
        )
    )


class BlockInvalid(ValidationError):
    """What is wrong with one block, and which it is."""

    def __init__(self, position: int, title: str, error: Any) -> None:
        self.position = position
        messages = ValidationError(error).messages
        super().__init__(
            [
                gettext("Block %(position)d (%(title)s): %(problem)s")
                % {
                    "position": position,
                    "title": title,
                    "problem": problem,
                }
                for problem in messages
            ],
            code="invalid_block",
        )


def clean_content(content: Any) -> dict[str, Any]:
    """*content* as it is stored; raises ``ValidationError`` for a document of
    another shape, an unknown type or version, and a value a mail cannot hold.
    A text or a setting that is still missing is not refused: a draft may be
    saved half-written, and ``newsletter.readiness`` says what it lacks."""
    if (
        not isinstance(content, dict)
        or set(content) != {"blocks"}
        or not isinstance(content["blocks"], list)
    ):
        raise ValidationError(
            gettext("This is not a list of blocks."), code="invalid_content"
        )
    if len(content["blocks"]) > MAX_BLOCKS:
        raise ValidationError(
            gettext("A campaign takes at most %(most)d blocks.")
            % {"most": MAX_BLOCKS},
            code="too_many_blocks",
        )
    problems: list[ValidationError] = []
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for position, block in enumerate(content["blocks"], start=1):
        kind = _type_of(block)
        title = str(kind.title) if kind else "?"
        try:
            if kind is None:
                raise ValidationError(gettext("There is no such block."))
            check_schema(kind.schema(), block)
            if not _ID.fullmatch(block["id"]) or block["id"] in seen:
                raise ValidationError(gettext("Its id is not its own."))
            seen.add(block["id"])
            cleaned.append(_cleaned(kind, block))
        except ValidationError as error:
            problems.append(BlockInvalid(position, title, error))
    if problems:
        raise ValidationError(problems)
    return {"blocks": cleaned}


def gone_pictures(content: Mapping[str, Any]) -> list[int]:
    """The places of the picture blocks whose file is no longer there."""
    storage = TenantFileSystemStorage()
    return [
        position
        for position, block in enumerate(blocks_of(content), start=1)
        if block.type.name == "picture"
        and not block.is_empty
        and not storage.exists(block.settings["image"])
    ]


def validate_content(content: Any) -> None:
    clean_content(content)


def _type_of(block: Any) -> BlockType | None:
    named = block.get("type") if isinstance(block, dict) else None
    match = _VERSIONED.fullmatch(named) if isinstance(named, str) else None
    kind = TYPES.get(match[1]) if match else None
    return kind if kind is not None and kind.key == named else None


def _cleaned(kind: BlockType, block: dict[str, Any]) -> dict[str, Any]:
    values = dict(block["settings"])
    if url := values.get("url"):
        _check_link(url)
    if kind.name == "picture":
        values = _measured(values)
    return {
        "id": block["id"],
        "type": kind.key,
        "settings": values,
        "texts": {
            code: {
                name: _cleaned_text(name, value)
                for name, value in texts.items()
                if value.strip()
            }
            for code, texts in block["texts"].items()
        },
    }


def _check_link(url: str) -> None:
    """An address of the web, or a page of the store (``/offers``), as in a
    text's links."""
    if url.startswith("/") and not url.startswith("//"):
        return
    WebURLValidator(schemes=["http", "https"])(url)


def _measured(values: dict[str, Any]) -> dict[str, Any]:
    """The picture's settings with its file's own size: a mail program that
    reads no style sheet draws it by its ``width`` and ``height``."""
    rest = {
        name: value
        for name, value in values.items()
        if name not in ("width", "height")
    }
    if not (image := values.get("image")):
        rest.pop("image", None)
        return rest
    if image.lower().endswith(".svg"):
        raise ValidationError(
            gettext(
                "Many mail programs do not show an SVG picture. Upload a "
                "JPEG or a PNG."
            ),
            code="picture_svg",
        )
    storage = TenantFileSystemStorage()
    # The editor's upload answers with the file's address.
    name = media_name(image) or image
    size = natural_size_of(name, storage)
    if size is None and {"width", "height"} <= values.keys():
        # Measured when it was chosen, and gone from the storage since: that
        # is ``gone_pictures`` to say, or the campaign could not be copied.
        return {**values, "image": name}
    if size is None:
        raise ValidationError(
            gettext("The picture's file cannot be read. Upload it again."),
            code="picture_unreadable",
        )
    return {**rest, "image": name, "width": size[0], "height": size[1]}


def _cleaned_text(name: str, value: str) -> str:
    if name != "body":
        return value.strip()
    # As a ``RichTextField`` saves it.
    validate_rich_text(value)
    validate_campaign_body(value)
    return stored_rich_text(value)


def lacking(
    content: Mapping[str, Any], language: str
) -> Iterator[tuple[int, Block]]:
    """The blocks with a text not written in *language*, by their place."""
    for position, block in enumerate(blocks_of(content), start=1):
        if block.lacks_text(language):
            yield position, block
