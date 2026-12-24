"""``agent.proposal_page``: how one cell of a proposal reads."""

from __future__ import annotations

from django.utils import translation
from rest_framework.fields import DecimalField

from agent.proposal_page import _proposed_cell


def test_an_amount_is_shown_with_its_decimals_and_a_cleared_one_as_empty():
    field = DecimalField(max_digits=11, decimal_places=2, allow_null=True)

    with translation.override("en"):
        shown = [_proposed_cell(field, value, value) for value in (12.4, None)]

    assert shown == ["12.40", "(empty)"]
