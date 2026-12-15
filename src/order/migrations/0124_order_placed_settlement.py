"""An order keeps how it was placed to be paid.

``placed_settlement`` is the ``settlement`` of the order's pay way when the
order is placed. The ad-platform senders (``ga4_mp``, ``google_ads_dm``,
``meta_capi``) read it to decide whether the purchase is reported at
``order_created`` (placed offline) or at ``order_paid`` (placed online), so
staff re-pointing an unpaid online order to bank transfer no longer makes
neither moment report it.

The column is added with ``db_default="online"``, so the release still
serving, which never names it, keeps inserting orders while this one rolls
out. ``0125`` copies each existing order's current pay way settlement onto it.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0123_order_withdrawal_days_min_validate"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="placed_settlement",
            field=models.CharField(
                choices=[
                    ("online", "Paid online at checkout"),
                    (
                        "courier_cash",
                        "Cash or card to the courier on delivery",
                    ),
                    ("carrier_terminal", "Paid to the carrier before pickup"),
                    (
                        "offline_transfer",
                        "Settled off-platform (e.g. bank transfer)",
                    ),
                ],
                db_default="online",
                default="online",
                editable=False,
                help_text=(
                    "How the money was to change hands when the order was "
                    "placed, fixed then. Switching the order to another "
                    "payment method later does not move it."
                ),
                max_length=32,
                verbose_name="Settlement when placed",
            ),
        ),
    ]
