from __future__ import annotations

import pytest

from tests.integration.product.catalogue.shops import (
    answered,
    exported,
    rates,
)
from tests.integration.product.catalogue.uploads import rows_of

pytestmark = pytest.mark.usefixtures("media")


@pytest.fixture(autouse=True)
def _rates():
    rates()


@pytest.mark.parametrize("language", ["el", "en"])
def test_look(owner, language):
    this = answered(owner, exported(language))
    print(this.refusal)
    for n in this.notices:
        print(n)
    for r in rows_of(this):
        print("----", r.number, r.code, r.action, r.with_vat)
        print({k: v[1] for k, v in r.changes.items()})
        for p in r.problems:
            print("   !", p["column"], p["blocks"], p["text"])
