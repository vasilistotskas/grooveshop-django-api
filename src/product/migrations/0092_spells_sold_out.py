"""Mark the time each product was sold out in its price record.

Until this release a sold-out product counted as on sale, so the lowest price
of the 30 days before a reduction could be one nobody could buy at.
``HistoricalProduct`` keeps ``stock`` for a year: every sale, return, import
and edit saved a row. How: ``product.migration_helpers.mark_time_off_sale``.

The release still serving records no sell-out, so what happens until the new
one does is caught up by the price run, which dates it then.
"""

from django.db import migrations, models

from product.migration_helpers import mark_time_off_sale
from tenant.migration_helpers import queue_price_run


class Migration(migrations.Migration):
    dependencies = [
        ("product", "0091_spells_off_sale"),
        ("tenant", "0068_deferred_dispatch"),
    ]

    operations = [
        migrations.AlterField(
            model_name="productpricespell",
            name="on_sale",
            field=models.BooleanField(
                db_default=True,
                default=True,
                help_text="Whether shoppers could buy the product at this price: it was shown and in stock. A price it had while it was not is never named as an earlier price.",
                verbose_name="On sale",
            ),
        ),
        mark_time_off_sale(
            ("active", "is_deleted", "stock"),
            lambda active, is_deleted, stock: (
                active and not is_deleted and stock > 0
            ),
        ),
        queue_price_run(),
    ]
