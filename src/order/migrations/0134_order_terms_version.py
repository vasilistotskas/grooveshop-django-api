"""An order points at the terms of use it was last placed under.

Adds only ``Order.terms_version``, nullable: the release still serving never
names it, and the orders it places during the rollout leave it empty, as
every order placed before has. Their confirmation reads their acceptance
rows (``order.confirmation_documents.placed_under_terms``); the next release
fills the field from those rows, once no writer that leaves it empty is
serving. No index: nothing looks orders up by it.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0133_refund_line_claims_backfill"),
        ("page_config", "0041_drop_layout_and_menu_tables"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="terms_version",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                editable=False,
                help_text="The version of the store's terms of use the order was last placed under. Empty for an order that recorded none.",
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="page_config.legaldocumentversion",
                verbose_name="Terms of use version",
            ),
        ),
    ]
