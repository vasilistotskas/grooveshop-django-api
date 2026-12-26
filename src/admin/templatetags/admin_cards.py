"""The template side of ``admin.cards``."""

from __future__ import annotations

from typing import Any

from django import template

from admin import cards as layout

register = template.Library()


@register.simple_tag
def cards(cl: Any, headers: Any, results: Any) -> dict[str, Any]:
    return layout.card_list(cl.model_admin, cl.list_display, headers, results)


register.filter("actions_cell", layout.actions_cell)
