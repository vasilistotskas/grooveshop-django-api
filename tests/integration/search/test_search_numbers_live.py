"""Paging numbers in the search query string, against the live engine.

Meilisearch reads ``offset`` and ``limit`` as unsigned 64-bit integers and
clamps both to the index's ``maxTotalHits``, so the largest number the API
accepts (``core.utils.ids.MAX_ID``) is one the engine answers, never a
``MeilisearchApiError``.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from core.utils.ids import MAX_ID
from tests.conftest import requires_meilisearch

pytestmark = pytest.mark.django_db


@requires_meilisearch
@pytest.mark.parametrize("route", ["search-product", "search-blog-post"])
def test_the_largest_paging_numbers_the_api_accepts_are_answered(route):
    response = APIClient().get(
        reverse(route),
        {"query": "a", "offset": str(MAX_ID), "limit": str(MAX_ID)},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["results"] == []
