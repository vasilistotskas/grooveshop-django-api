"""The part of a topic a campaign is for: what the store picked, as it is
saved on the campaign.

Typed and closed: these conditions and no others, none of them about health,
age or anything a reader did not do as a purchase, and no free query.
``newsletter.audience`` finds who meets them, always among the topic's own
readers.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from core.json_schema import JSONSchemaValidator


def schema() -> dict[str, Any]:
    """What a campaign's ``part`` may hold; ``{}`` is the whole topic."""
    purchases = ("last_from", "last_before", "category")
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "language": {"enum": [code for code, _name in settings.LANGUAGES]},
            "bought": {"type": "boolean"},
            "last_from": {"type": "string", "format": "date"},
            "last_before": {"type": "string", "format": "date"},
            "category": {"type": "integer", "minimum": 1},
        },
        # Who never bought has no last purchase and no category.
        "if": {
            "properties": {"bought": {"const": False}},
            "required": ["bought"],
        },
        "then": {"properties": dict.fromkeys(purchases, False)},
    }


_validate = JSONSchemaValidator("newsletter.part.schema")


@dataclass(frozen=True, slots=True, kw_only=True)
class Part:
    """The conditions a reader has to meet, all of them. None is no
    condition."""

    #: The language they read (``audience.Reader.language``).
    language: str | None = None
    #: Whether they have ever bought.
    bought: bool | None = None
    #: Their last purchase was on this day or later.
    last_from: date | None = None
    #: Their last purchase was before this day.
    last_before: date | None = None
    #: They bought from this category, or one below it.
    category: int | None = None

    @property
    def by_purchases(self) -> bool:
        """Whether it chooses by what they bought, or did not."""
        return self != Part(language=self.language)

    @classmethod
    def read(cls, saved: dict[str, Any]) -> Part:
        """*saved* as conditions; raises ``ValidationError`` for anything
        else."""
        _validate(saved)
        first, before = saved.get("last_from"), saved.get("last_before")
        part = cls(
            language=saved.get("language"),
            bought=saved.get("bought"),
            last_from=date.fromisoformat(first) if first else None,
            last_before=date.fromisoformat(before) if before else None,
            category=saved.get("category"),
        )
        if (
            part.last_from
            and part.last_before
            and part.last_from >= part.last_before
        ):
            raise ValidationError(
                _("The first day must be earlier than the second.")
            )
        return part

    def as_json(self) -> dict[str, Any]:
        found = {each.name: getattr(self, each.name) for each in fields(self)}
        return {
            name: value.isoformat() if isinstance(value, date) else value
            for name, value in found.items()
            if value is not None
        }


def validate_part(saved: Any) -> None:
    Part.read(saved)
