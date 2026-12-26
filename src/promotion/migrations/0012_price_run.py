"""Record what everybody is offered beside the prices shown.

``product.models.offer_spell`` holds it from this release on: the offers that
run now are recorded as soon as it serves, not at the next nightly run.
"""

from django.db import migrations

from tenant.migration_helpers import queue_price_run


class Migration(migrations.Migration):
    dependencies = [
        ("promotion", "0011_price_run"),
        ("product", "0099_productofferspell"),
        ("tenant", "0068_deferred_dispatch"),
    ]

    operations = [queue_price_run()]
