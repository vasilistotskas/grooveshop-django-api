"""Take the fixed amounts and the capped percentages out of the prices shown.

A product page showed them on every piece, while a cart gives them once. The
records follow what the code now counts (``promotion.offers.REDUCES_PRICE``)
as soon as the new release serves, not at the next nightly run.
"""

from django.db import migrations

from tenant.migration_helpers import queue_price_run


class Migration(migrations.Migration):
    dependencies = [
        ("promotion", "0009_stacking_help_texts"),
        ("product", "0091_spells_off_sale"),
        ("tenant", "0068_deferred_dispatch"),
    ]

    operations = [queue_price_run()]
