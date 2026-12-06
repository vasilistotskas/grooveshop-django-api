"""``seed_all`` finds an app's factories where they are defined.

``country.factories`` imports ``RegionFactory`` to create a country's
regions; counted as a country factory, ``seed_all --apps country`` seeded
regions too and ``--exclude-apps region`` did not exclude them.
"""

from __future__ import annotations

import io

from django.core.management.color import no_style

from country.factories import CountryFactory
from devtools.management.commands.seed_all import FactoryDiscovery


def test_a_factory_imported_from_another_app_is_not_discovered_as_its_own():
    discovery = FactoryDiscovery(io.StringIO(), no_style())

    found = discovery._extract_factories_from_module("country.factories")

    assert found == [CountryFactory]
