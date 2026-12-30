"""One settlement credit per receipt: ``credit_one_settlement_per_receipt``.

An order's second receipt can be settled too. The constraint per order (``0074``), which
the release that serves holds to (``contract_of``) and ``0150`` drops, is the
stricter one, so no duplicate can be there.
"""

from django.db import migrations, models

from core.db.migration_operations import AddUniqueConstraintAdaptively


class Migration(migrations.Migration):
    # Lets the PreSync job build CONCURRENTLY; see AddUniqueConstraintAdaptively.
    atomic = False

    contract_of = [("order", "0074_mydata_retail_credits")]

    dependencies = [
        ("order", "0148_invoice_one_in_force_per_order"),
    ]

    operations = [
        AddUniqueConstraintAdaptively(
            "retailcredit",
            models.UniqueConstraint(
                condition=models.Q(reason="SETTLEMENT"),
                fields=["invoice"],
                name="credit_one_settlement_per_receipt",
            ),
        ),
    ]
