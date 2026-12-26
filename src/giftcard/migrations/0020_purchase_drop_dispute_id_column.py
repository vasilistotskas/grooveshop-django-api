"""Drop ``giftcard_purchase.dispute_id``: the contract of ``0018``.

The release that shipped ``0018`` neither reads nor writes the column
(``GiftCardDispute`` names a purchase's disputes instead), and it is what
runs when this one migrates. The reverse adds the column back with its
database default, empty.
"""

from django.db import migrations


class Migration(migrations.Migration):
    contract_of = [("giftcard", "0018_purchase_dispute_id_out_of_state")]

    dependencies = [
        ("giftcard", "0019_expires_at_help_text"),
    ]

    operations = [
        migrations.RunSQL(
            "ALTER TABLE giftcard_purchase DROP COLUMN IF EXISTS dispute_id",
            reverse_sql=(
                "ALTER TABLE giftcard_purchase "
                "ADD COLUMN IF NOT EXISTS dispute_id "
                "varchar(255) NOT NULL DEFAULT ''"
            ),
        ),
    ]
