"""Validate ``order_withdrawal_days_min``, added ``NOT VALID`` in ``0121``.

Every existing row holds 14 or the store's longer window (``0122``), so the
scan finds nothing to refuse. ``VALIDATE CONSTRAINT`` takes a lock that lets
reads and writes continue.
"""

from django.contrib.postgres.operations import ValidateConstraint
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0122_order_withdrawal_period_backfill"),
    ]

    operations = [
        ValidateConstraint("order", "order_withdrawal_days_min"),
    ]
