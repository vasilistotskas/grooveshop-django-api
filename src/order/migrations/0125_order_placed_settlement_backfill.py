"""Give each existing order the settlement its pay way has now.

Before ``placed_settlement`` the senders read the order's pay way when the
event fired, so for an order that existed the pay way's settlement is the
nearest record of how it was placed (a pay way re-pointed by staff before
this release is not knowable). ``0124`` gave every row ``online``, which is
right for an order with an online pay way or none, so only the rows whose
pay way settles another way are written.

The release still serving inserts orders without the column while this one
rolls out, so an order it places then keeps ``online`` whatever its pay way.
A cash-on-delivery one among them was already reported at ``order_created``
by that release, and each sender's log turns the later ``order_paid`` into a
no-op; only a sender switched on between its placement and its payment
reports it at payment. A later re-copy could not tell those rows from online
orders staff re-pointed after this release, so none is made.

The pay way is in the same schema as the order. Own migration, as
``docs/migrations.md`` asks for a data migration. Reverse is a no-op:
dropping the column (``0124``) is the reverse.
"""

from django.db import migrations
from django.db.models import OuterRef, Subquery

ONLINE = "online"


def copy_pay_way_settlement(apps, schema_editor):
    Order = apps.get_model("order", "Order")
    PayWay = apps.get_model("pay_way", "PayWay")
    alias = schema_editor.connection.alias

    settlement = PayWay.objects.using(alias).filter(pk=OuterRef("pay_way_id"))
    Order.objects.using(alias).filter(pay_way__isnull=False).exclude(
        pay_way__settlement=ONLINE
    ).update(placed_settlement=Subquery(settlement.values("settlement")))


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0124_order_placed_settlement"),
        # ``settlement`` exists from this migration on.
        (
            "pay_way",
            "0020_payway_settlement_alter_payway_is_online_payment_and_more",
        ),
    ]

    operations = [
        migrations.RunPython(
            copy_pay_way_settlement, migrations.RunPython.noop
        ),
    ]
