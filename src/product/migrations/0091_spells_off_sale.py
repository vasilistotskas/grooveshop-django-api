"""Mark the time each product was off sale in its price record.

Until 0090 a spell did not say whether shoppers could open the product, so
the lowest price of the 30 days before a reduction could be one nobody was
offered. ``HistoricalProduct`` knows: it keeps ``active`` and ``is_deleted``
for a year, longer than the spells have existed for a product saved since.
How: ``product.migration_helpers.mark_time_off_sale``.

The reverse is a no-op: 0090's reverse drops the column.
"""

from django.db import migrations

from product.migration_helpers import mark_time_off_sale


class Migration(migrations.Migration):
    dependencies = [
        ("product", "0090_price_spell_on_sale"),
        ("tenant", "0068_deferred_dispatch"),
    ]

    operations = [
        mark_time_off_sale(
            ("active", "is_deleted"),
            lambda active, is_deleted: active and not is_deleted,
        ),
    ]
