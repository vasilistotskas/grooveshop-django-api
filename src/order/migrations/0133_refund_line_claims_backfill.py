"""Fill ``line_claimed`` on the refunds by lines already made.

A refund claimed for a line what its rows for it hold, over all its shares,
the declined ones included. What a reversal took off a row before this ran is
not recorded anywhere, so such a refund reads as having claimed what it still
holds; no store had a refund by lines when this was written.

Own migration, as ``docs/migrations.md`` asks for a data migration. Reverse is
a no-op: dropping the column (``0132``) is the reverse.
"""

from collections import defaultdict
from decimal import Decimal

from django.db import migrations

#: ``ChargeKind.GOODS`` when this migration was written, copied: a migration
#: does not follow the code it was written for.
GOODS = "goods"


def record_claims(apps, schema_editor):
    rows = apps.get_model("order", "CreditAllocation").objects.using(
        schema_editor.connection.alias
    )
    claims = defaultdict(list)
    for row in rows.filter(
        kind=GOODS,
        item__isnull=False,
        refund_attempt__request_id__isnull=False,
        line_claimed=0,
    ).select_related("refund_attempt"):
        claims[row.refund_attempt.request_id, row.item_id].append(row)
    for parts in claims.values():
        claimed = sum(
            (part.amount.amount + part.points for part in parts), Decimal(0)
        )
        rows.filter(pk__in=[part.pk for part in parts]).update(
            line_claimed=claimed
        )


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0132_refund_line_claims"),
    ]

    operations = [
        migrations.RunPython(record_claims, migrations.RunPython.noop),
    ]
