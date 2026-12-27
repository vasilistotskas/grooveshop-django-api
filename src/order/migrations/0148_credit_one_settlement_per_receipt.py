"""One settlement credit per receipt: ``credit_one_settlement_per_receipt``.

An order's second receipt can be settled too. The constraint per order, which
the release that serves holds to (``contract_of``) and ``0149`` drops, is the
stricter one, so no duplicate can be there.
"""

from django.db import migrations, models

from core.db.migration_operations import AddUniqueConstraintAdaptively


class Migration(migrations.Migration):
    # Lets the PreSync job build CONCURRENTLY; see AddUniqueConstraintAdaptively.
    atomic = False

    contract_of = [("order", "0145_collections_named_by_their_parcel")]

    dependencies = [
        ("order", "0147_invoice_one_in_force_per_order"),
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
