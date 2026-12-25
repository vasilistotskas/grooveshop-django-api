"""``{{ card.expires_at|last_day|date:"SHORT_DATE_FORMAT" }}``: an end, as the
last day it still holds (``core.utils.dates.last_day``)."""

from __future__ import annotations

from django import template

from core.utils import dates

register = template.Library()

register.filter("last_day", dates.last_day)
