"""A tier edit must not stay invisible behind the storefront's cache.

The ladder (``loyalty-tiers``), the anonymous summary
(``LoyaltySummaryAnon``) and the ``/loyalty-program`` page are cached by the
storefront; ``loyalty`` had no ``invalidated_by``, so an edited tier was
served as it was until each cache expired.

The classes are ``transaction=True``: the purge is queued on commit, which
the suite's autouse fixture otherwise runs at once.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.db import connection, transaction

from core.cache.invalidation import (
    _pending_codes,
    connect_surface_invalidation,
    disconnect_surface_invalidation,
)
from loyalty.factories.tier import LoyaltyTierFactory
from loyalty.models.tier import LoyaltyTier

real_commits = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _connected():
    _pending_codes(connection.schema_name).clear()
    connect_surface_invalidation(force=True)
    yield
    disconnect_surface_invalidation()
    _pending_codes(connection.schema_name).clear()


@pytest.fixture
def purge():
    with mock.patch("core.cache.service.CacheService.purge") as purge_mock:
        purge_mock.return_value = mock.Mock(
            failed_surfaces=[], django_headline=0, nuxt_headline=1
        )
        yield purge_mock


def _codes(purge_mock) -> list[str]:
    assert purge_mock.call_count == 1, (
        f"expected exactly one purge, got {purge_mock.call_count}"
    )
    return list(purge_mock.call_args.args[0])


@real_commits
class TestTierEditsPurgeTheLoyaltySurface:
    def test_saving_a_tier_purges_the_loyalty_surface_on_commit(self, purge):
        with transaction.atomic():
            LoyaltyTierFactory(required_level=7)
            assert purge.call_count == 0, "must wait for commit"

        assert _codes(purge) == ["loyalty"]

    def test_editing_only_a_tier_name_purges_it_too(self, purge):
        """parler keeps each language in its own row, so a rename written
        on the translation leaves the tier itself untouched."""
        tier = LoyaltyTierFactory(required_level=8)
        translation = tier.translations.first()
        purge.reset_mock()
        _pending_codes(connection.schema_name).clear()

        with transaction.atomic():
            translation.name = "Renamed"
            translation.save(update_fields=["name"])

        assert _codes(purge) == ["loyalty"]

    def test_deleting_a_tier_purges_it(self, purge):
        tier = LoyaltyTierFactory(required_level=9)
        purge.reset_mock()
        _pending_codes(connection.schema_name).clear()

        with transaction.atomic():
            LoyaltyTier.objects.filter(pk=tier.pk).first().delete()

        assert _codes(purge) == ["loyalty"]
