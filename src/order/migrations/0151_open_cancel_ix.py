"""What the myDATA sweep reads every five minutes: the few documents whose cancel
has no answer (``mydata_cancel_unanswered_at``, added in ``0147``)."""

from django.contrib.postgres.indexes import BTreeIndex
from django.db import migrations, models

from core.db.migration_operations import AddIndexAdaptively


class Migration(migrations.Migration):
    # Lets the PreSync job build CONCURRENTLY; see AddIndexAdaptively.
    atomic = False

    dependencies = [
        ("order", "0150_more_than_one_receipt_per_order"),
    ]

    operations = [
        AddIndexAdaptively(
            document,
            BTreeIndex(
                fields=["updated_at"],
                condition=models.Q(mydata_cancel_unanswered_at__isnull=False),
                name=name,
            ),
        )
        for document, name in (
            ("invoice", "invoice_open_cancel_ix"),
            ("retailcredit", "credit_open_cancel_ix"),
            ("returnreceipt", "returnrcpt_open_cancel_ix"),
        )
    ]
