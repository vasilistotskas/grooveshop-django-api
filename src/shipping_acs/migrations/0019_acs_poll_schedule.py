"""Schedule each ACS tracking poll (django #897).

``next_poll_at`` is when the shipment is due again and
``tracking_unknown_since`` when ACS first answered that it does not know
the voucher. Both nullable: a shipment never polled under the schedule is
due at once, and the release still serving does not write them.

The batch selects and orders by ``next_poll_at`` now, so the two
``last_polled_at`` indexes nobody reads go. The new index is built
through ``AddIndexAdaptively`` (CONCURRENTLY outside a transaction, the
PreSync job; plainly inside one, tenant provisioning), hence
``atomic = False``.
"""

import django.contrib.postgres.indexes
from core.db.migration_operations import AddIndexAdaptively
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction.
    atomic = False

    dependencies = [
        ('shipping_acs', '0018_acs_voucher_hold'),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name='acsshipment',
            name='acs_shipment_polled_ix',
        ),
        migrations.RemoveIndex(
            model_name='acsshipment',
            name='acs_shipment_state_polled_ix',
        ),
        migrations.AddField(
            model_name='acsshipment',
            name='next_poll_at',
            field=models.DateTimeField(blank=True, help_text='When ACS is asked about this shipment again: every run once ACS knows the voucher, less and less often while it does not.', null=True, verbose_name='Next poll at'),
        ),
        migrations.AddField(
            model_name='acsshipment',
            name='tracking_unknown_since',
            field=models.DateTimeField(blank=True, help_text="When ACS first answered that it does not know the voucher; empty once it does. ACS knows a voucher from the parcel's first scan.", null=True, verbose_name='Tracking unknown since'),
        ),
        migrations.AlterField(
            model_name='acsshipment',
            name='last_polled_at',
            field=models.DateTimeField(blank=True, help_text='When ACS was last asked about this shipment.', null=True, verbose_name='Last polled at'),
        ),
        AddIndexAdaptively(
            model_name='acsshipment',
            index=django.contrib.postgres.indexes.BTreeIndex(fields=['next_poll_at'], name='acs_shipment_next_poll_ix'),
        ),
    ]
