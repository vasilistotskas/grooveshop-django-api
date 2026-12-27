"""The formats this project corrects (``core.formats``)."""

from __future__ import annotations

import json
import re

from django.http import HttpResponse
from django.test import RequestFactory
from django.utils import translation
from django.utils.formats import get_format
from django.views.i18n import JavaScriptCatalog


def _week_starts_in_the_date_picker() -> int:
    """The catalogue the admin's calendar reads (``admin:jsi18n``)."""
    response = JavaScriptCatalog.as_view(packages=["django.contrib.admin"])(
        RequestFactory().get("/admin/jsi18n/")
    )
    assert isinstance(response, HttpResponse)
    script = response.content.decode()
    [formats] = re.findall(
        r"django\.formats = (\{.*?\n  \});", script, re.DOTALL
    )
    return int(json.loads(formats)["FIRST_DAY_OF_WEEK"])


def test_the_greek_calendar_starts_on_monday():
    with translation.override("el"):
        assert get_format("FIRST_DAY_OF_WEEK") == 1
        assert _week_starts_in_the_date_picker() == 1


def test_the_other_greek_formats_stay_djangos():
    with translation.override("el"):
        assert get_format("SHORT_DATE_FORMAT") == "d/m/Y"
        assert get_format("DECIMAL_SEPARATOR") == ","
