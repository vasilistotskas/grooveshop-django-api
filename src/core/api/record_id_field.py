"""The API's record id field: the number ``core.utils.ids.parse_id`` reads.

DRF's ``IntegerField`` takes ``" 7"``, ``"٤"`` and ``"7.0"`` for an id, so a
value one place reads as no record (a query string, which goes through
``parse_id``) would be a record in a request body. A body that names a record
by id reads it the same way, here.
"""

from __future__ import annotations

from typing import Any

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from core.utils.ids import parse_id


@extend_schema_field({"type": "integer", "minimum": 1})
class RecordIdField(serializers.Field):
    """A positive record id: a JSON integer or a string of ASCII digits, at
    most a bigint. Anything else (a float, a boolean, a signed or spaced
    string, a digit of another script) is a validation error."""

    default_error_messages = {"invalid": _("A valid integer is required.")}

    def to_internal_value(self, data: Any) -> int:
        record_id = (
            parse_id(str(data))
            if isinstance(data, int | str) and not isinstance(data, bool)
            else None
        )
        if record_id is None:
            self.fail("invalid")
        return record_id

    def to_representation(self, value: int) -> int:
        return value
