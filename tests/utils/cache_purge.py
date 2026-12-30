"""Fixture recording surface codes handed to ``CacheService.purge``."""

from __future__ import annotations

from collections.abc import Iterator
from unittest import mock

import pytest


class Purged:
    def __init__(self, purge: mock.Mock) -> None:
        self._purge = purge

    def __call__(self) -> set[str]:
        return {
            code for call in self._purge.call_args_list for code in call.args[0]
        }

    def reset(self) -> None:
        self._purge.reset_mock()


@pytest.fixture
def purged() -> Iterator[Purged]:
    """The surface codes handed to ``CacheService.purge``, flattened."""
    with mock.patch("core.cache.service.CacheService.purge") as purge:
        purge.return_value = mock.Mock(
            failed_surfaces=[], django_headline=0, nuxt_headline=0
        )
        yield Purged(purge)
