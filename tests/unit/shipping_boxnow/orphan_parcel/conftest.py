"""Fixtures of the orphan-parcel tests: a private cache and a fake BoxNow."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.cache.backends.locmem import LocMemCache

from shipping_boxnow.client import BoxNowClient
from tests.unit.shipping_boxnow.orphan_parcel.support import FakeBoxNowHttp


@pytest.fixture(autouse=True)
def _private_cache():
    """The token cache, private to this test (see ``test_client.py``)."""
    local = LocMemCache(f"boxnow-orphan-{uuid4()}", {})
    with patch("django.core.cache.cache", local):
        yield


@pytest.fixture
def http():
    fake = FakeBoxNowHttp()

    class _Client(BoxNowClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(session=fake, **kwargs)

    with patch("shipping_boxnow.client.BoxNowClient", _Client):
        yield fake
