"""Isolate loyalty integration tests from the seeded default tiers.

See ``tests/unit/loyalty/conftest.py`` for the rationale.
"""

from __future__ import annotations

import pytest

from loyalty.models.tier import LoyaltyTier


@pytest.fixture(autouse=True)
def _clear_seeded_loyalty_tiers(db):
    LoyaltyTier.objects.all().delete()
