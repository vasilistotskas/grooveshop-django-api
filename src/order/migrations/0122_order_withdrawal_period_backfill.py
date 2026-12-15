"""Give each existing order the withdrawal period its store promised.

Until now the period was read from the store's ``RETURN_WINDOW_DAYS`` when a
statement arrived, so what an existing order's buyer was shown (the store's
legal pages read the same setting) is the store's window now. Each order
gets ``max(14, that window)``, in the schema of its own store.

``0121`` gave every row 14, which is what ``max(14, window)`` is for a store
whose window is at most 14, or has no row (the declared default is 0), so
only a store that lengthened its window needs the ``UPDATE``. The setting is
read through the historical ``Setting`` model, not ``store_setting``.

The release still serving reads the period from the setting, and its
inserts take the column's default of 14 in the meantime: an order it places
while this release rolls out keeps 14 whatever the store's window is.

Own migration, as ``docs/migrations.md`` asks for a data migration: the
``order`` table is altered by ``0121`` and ``0123`` around it. Reverse is a
no-op: dropping the column (``0121``) is the reverse.
"""

from django.db import migrations

#: ``order.models.withdrawal.LEGAL_WITHDRAWAL_DAYS`` when this migration was
#: written, copied: a migration does not follow the code it was written for.
LEGAL_WITHDRAWAL_DAYS = 14

WINDOW_SETTING = "RETURN_WINDOW_DAYS"


def copy_return_window(apps, schema_editor):
    Setting = apps.get_model("extra_settings", "Setting")
    Order = apps.get_model("order", "Order")
    alias = schema_editor.connection.alias

    window = (
        Setting.objects.using(alias)
        .filter(name=WINDOW_SETTING)
        .values_list("value_int", flat=True)
        .first()
    )
    if window is not None and window > LEGAL_WITHDRAWAL_DAYS:
        Order.objects.using(alias).all().update(withdrawal_period_days=window)


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0121_order_withdrawal_period_days"),
        # The Setting model must exist before its row is read.
        ("extra_settings", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(copy_return_window, migrations.RunPython.noop),
    ]
