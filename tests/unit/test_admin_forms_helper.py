"""``tests.utils.admin_forms`` reads a page as a browser does."""

from __future__ import annotations

import pytest
from django.http import HttpResponse

from tests.utils.admin_forms import browser_posts


@pytest.mark.parametrize("end", ["\n", "\r\n", "\r"])
def test_a_browser_sends_every_line_end_as_crlf(end):
    page = HttpResponse(
        f'<form id="x_form"><textarea name="a">\nOne{end}Two</textarea></form>'
    )

    assert browser_posts(page) == {"a": ["One\r\nTwo"]}
