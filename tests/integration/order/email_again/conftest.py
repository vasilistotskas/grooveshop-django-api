from __future__ import annotations

from unittest.mock import patch

import pytest
from django.utils import translation


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture(autouse=True)
def _pdf():
    with patch(
        "order.accounting.receipt_render.render_pdf_bytes",
        return_value=b"%PDF-rendered",
    ) as render:
        yield render
