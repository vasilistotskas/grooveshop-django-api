"""One receipt in force per order: ``invoice_one_in_force_per_order``.

It takes the place of the unique ``order`` column, which ``0150`` drops: until
then both hold, so nothing is ever unguarded. The release that serves writes
one receipt per order, held to it by that column since ``0031``, and never fills
``superseded_at`` (``contract_of``). No duplicate can be there.
"""

from django.db import migrations, models

from core.db.migration_operations import AddUniqueConstraintAdaptively


class Migration(migrations.Migration):
    # Lets the PreSync job build CONCURRENTLY; see AddUniqueConstraintAdaptively.
    atomic = False

    contract_of = [("order", "0031_invoicecounter_invoice")]

    dependencies = [
        ("order", "0147_receipt_in_force"),
    ]

    operations = [
        AddUniqueConstraintAdaptively(
            "invoice",
            models.UniqueConstraint(
                condition=models.Q(superseded_at__isnull=True),
                fields=["order"],
                name="invoice_one_in_force_per_order",
            ),
        ),
    ]
