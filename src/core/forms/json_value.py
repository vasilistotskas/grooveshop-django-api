"""The box of a JSON column that always holds something.

Django reads an emptied JSON box as ``None``. A column with a default and no
``null`` cannot store that, and the form does not refuse it (the column is
optional), so the save ended in the database's refusal and a server error.
Here an emptied box is what a new row starts with: an empty object or list.
``admin.base`` gives these fields to every such column of the admin.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django import forms
from django.db import models
from unfold.fields import UnfoldAdminJSONSchemaField


def keeps_a_value(db_field: models.Field) -> bool:
    """Whether *db_field* is optional in a form and never null in a row."""
    return (
        isinstance(db_field, models.JSONField)
        and db_field.blank
        and not db_field.null
        and db_field.has_default()
    )


class KeptJSONField(forms.JSONField):
    def __init__(
        self, *args: Any, when_empty: Callable[[], Any], **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self.when_empty = when_empty

    def to_python(self, value: Any) -> Any:
        read = super().to_python(value)
        return self.when_empty() if read is None else read


class KeptJSONSchemaField(KeptJSONField, UnfoldAdminJSONSchemaField):
    """The same, edited through the column's schema."""
