"""The template side of ``admin.cards``."""

from __future__ import annotations

from typing import Any

from django import template

from admin.cards import card_list

register = template.Library()


@register.simple_tag
def cards(cl: Any, headers: Any, results: Any) -> dict[str, Any]:
    return card_list(cl.model_admin, cl.list_display, headers, results)
