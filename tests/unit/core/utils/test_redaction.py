"""Unit tests for ``core.utils.redaction`` (including the phone matcher)."""

from __future__ import annotations

import pytest

from core.utils import redaction as core_redaction
from core.utils.redaction import (
    REDACTED,
    contains_contact_details,
    phone_spans,
    redact,
)
from devtools.anonymise import redaction as devtools_redaction
from devtools.anonymise import scan as devtools_scan


@pytest.mark.parametrize(
    "number",
    [
        "694 123 4567",
        "6944-123-456",
        "210 1234567",
        "210-123-4567",
        "0030 694 123 4567",
        "+30 6941234567",
        "99123456",
        "99 123456",
        "22123456",
        "+357 99 123456",
        "00357 22 123456",
        "694\n1234567",
        "694\r\n123\t4567",
    ],
)
def test_phone_spans_find_greek_numbers_in_any_written_form(number: str):
    text = f"Call me at {number} today."
    spans = phone_spans(text)

    assert len(spans) == 1
    start, end = spans[0]
    assert text[start:end] == number


def test_redact_with_phones_replaces_numbers_and_keeps_dates_prices_and_order_numbers():
    text = (
        "Order #2026-00142 placed 12/05/2026 for 49.90 EUR. "
        "Call 694 123 4567 or 210-123-4567."
    )
    result = redact(text, [], phones=True)

    assert "2026-00142" in result
    assert "12/05/2026" in result
    assert "49.90" in result
    assert "694 123 4567" not in result
    assert "210-123-4567" not in result
    assert result.count(REDACTED) == 2


def test_redact_with_phones_replaces_a_cypriot_local_number():
    result = redact("Call 99123456 or 22 123456 today.", [], phones=True)

    assert result == f"Call {REDACTED} or {REDACTED} today."


def test_redact_without_phones_leaves_numbers_as_before():
    text = "Call 694 123 4567 or email test@example.com."
    result = redact(text, [], emails=True)

    assert "694 123 4567" in result
    assert "test@example.com" not in result
    assert REDACTED in result


def test_devtools_uses_the_core_phone_matcher():
    assert not hasattr(devtools_redaction, "_phone_spans")
    assert devtools_scan.phone_spans is core_redaction.phone_spans


@pytest.mark.parametrize(
    "text",
    [
        "694 123 4567",
        "6944-123-456",
        "+30 6941234567",
        "0030 694 123 4567",
        "99123456",
        "22 123456",
        "alice@example.com",
        "reach me at alice.smith+tag@sub.example.gr",
    ],
)
def test_contains_contact_details_detects_phones_and_emails(text: str):
    assert contains_contact_details(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "espresso",
        "Order #2026-00142 placed 12/05/2026 for 49.90 EUR",
        "fast delivery",
        "order 10024512",
        "ref 12345678",
        "20261017",
    ],
)
def test_contains_contact_details_allows_ordinary_text(text: str):
    assert contains_contact_details(text) is False
