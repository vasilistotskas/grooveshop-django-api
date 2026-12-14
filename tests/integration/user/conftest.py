from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model


@pytest.fixture
def subject(db):
    """The account whose erasure a test is about."""
    return get_user_model().objects.create_user(
        email="subject@example.gr",
        password="pw",
        username="subject",
        first_name="Real",
        last_name="Person",
    )
