"""Give the dispute a purchase recorded until now a row of its own.

Its start was not recorded, so ``opened_at`` stays empty. A purchase that
names a dispute and says nothing of how it stands was disputed before that was
recorded; nothing is known to copy.
"""

from django.db import migrations


def record_disputes(apps, schema_editor):
    purchase_model = apps.get_model("giftcard", "GiftCardPurchase")
    dispute_model = apps.get_model("giftcard", "GiftCardDispute")
    for purchase in purchase_model.objects.exclude(dispute_status="").iterator():
        # Viva names a dispute by the sale, and an event can have written its
        # id in another letter case than the purchase, which is the one looked
        # up from now on. A purchase marked lost by 0014 has no id of its
        # dispute: the payment's own.
        sale_id = purchase.provider_transaction_id or purchase.payment_id
        dispute_model.objects.get_or_create(
            purchase=purchase,
            dispute_id=sale_id
            if purchase.provider_code == "viva_wallet"
            else purchase.dispute_id or sale_id,
            defaults={"status": purchase.dispute_status},
        )


class Migration(migrations.Migration):
    dependencies = [
        ("giftcard", "0016_dispute_hold_and_refused_delivery"),
    ]

    operations = [
        migrations.RunPython(record_disputes, migrations.RunPython.noop),
    ]
