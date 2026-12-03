"""The index the poll batch selects and orders by: ``next_poll_at`` (``0019``).

``AddIndexAdaptively`` builds it ``CONCURRENTLY`` in the PreSync job, where
``shipping_acs_acsshipment`` is live, and plainly inside the transaction a
new store's schema is provisioned in (``docs/migrations.md``). A re-run
after a failed build is safe: the operation drops an INVALID leftover first
and uses ``IF NOT EXISTS``.
"""

import django.contrib.postgres.indexes
from django.db import migrations

from core.db.migration_operations import AddIndexAdaptively


class Migration(migrations.Migration):
    # Lets the PreSync job build CONCURRENTLY; see AddIndexAdaptively.
    atomic = False

    dependencies = [
        ('shipping_acs', '0019_acs_poll_schedule'),
    ]

    operations = [
        AddIndexAdaptively(
            model_name='acsshipment',
            index=django.contrib.postgres.indexes.BTreeIndex(fields=['next_poll_at'], name='acs_shipment_next_poll_ix'),
        ),
    ]
