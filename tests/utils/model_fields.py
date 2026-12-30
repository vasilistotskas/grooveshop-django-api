"""A model's own column by name."""

from __future__ import annotations

from typing import Any

from django.db import models


def model_field(model: type[models.Model], name: str) -> models.Field[Any, Any]:
    """``_meta.get_field`` for a column of the model: that one may also answer
    a reverse relation, which has no default, choices or validators."""
    field = model._meta.get_field(name)
    assert isinstance(field, models.Field), f"{model.__name__}.{name}"
    return field
