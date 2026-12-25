"""Bring the percentages off the whole order into the prices shown.

``promotion.offers.REDUCES_PRICE`` counts them from this release on: the
records follow as soon as it serves, not at the next nightly run.
"""

from django.db import migrations

from tenant.migration_helpers import queue_price_run


class Migration(migrations.Migration):
    dependencies = [
        ("promotion", "0010_price_run"),
        ("product", "0091_spells_off_sale"),
        ("tenant", "0068_deferred_dispatch"),
    ]

    operations = [queue_price_run()]
