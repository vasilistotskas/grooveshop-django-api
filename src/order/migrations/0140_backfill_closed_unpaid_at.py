"""Give every order that closed unpaid the moment it did, and put the payment
of an open one whose gift card or points went back to PENDING.

``Order.closed_unpaid_at`` (0139) is stamped from now on; the turnover report
reads nothing else, so the orders from before are filled from what they hold
(``order.closed_unpaid_backfill``). Orders the previous release changes while
it still serves the rollout are not covered: ``manage.py
backfill_closed_unpaid`` after it covers them.
"""

from django.db import migrations

from order.closed_unpaid_backfill import backfill_closed_unpaid


def backfill(apps, schema_editor):
    backfill_closed_unpaid(apps)


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0139_order_closed_unpaid_at"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
