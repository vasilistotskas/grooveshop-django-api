"""An answer as the store's team reads it: in the admin, a file, an email."""

from __future__ import annotations

from typing import Any

from django.utils.translation import gettext as _


def answer_text(value: Any) -> str:
    """The ``value`` of one kept answer (``forms.values.check``) in words;
    empty for a question left empty."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return _("Yes") if value else _("No")
    if isinstance(value, list):
        return ", ".join(value)
    if isinstance(value, dict):
        return f"{value['start']} – {value['end']}"
    return str(value)


def answered(answers: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """``(question, answer)`` of a kept form, in its order."""
    return [(each["label"], answer_text(each["value"])) for each in answers]
