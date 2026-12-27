"""Name the cash collected before the ledger by the parcel it came with.

``0067`` gave every order a courier had collected cash for its
``COD_COLLECTION`` row under ``order-<id>``: at that time nothing read the
number of a collection. ``OfflineSettlementService.settle_cod_payment`` does
now. A courier's proof under a number the order has no collection of is
another payment, so the proof of that very cash (ACS's payout of those days
read again, ``book_collected_cash``) would be booked beside the row it already
has. Each row gets the number its courier proves the cash by, as every row
written since has it.

* An order has at most one shipment of a courier (``OneToOneField``), and the
  row says which courier: with a shipment of each, it takes its own courier's
  number.
* With no shipment of that courier, or one without a number (NULL or empty), the
  row stays as it is. No proof can come for it: a courier names a parcel. None in
  production on 27 December.
* A number that another row of the same courier holds already is refused by
  ``unique_payment_transaction_reference``, and the migration changes nothing:
  the same cash would be on the ledger twice, which is for a person to look at.

The release that serves while this runs never looks a collection up for an
order that is paid, and every order here is. Run again it finds no row left to
name. A refund of the cash points at the row by its id and is not touched.
"""

from django.db import migrations
from django.db.models import CharField, Exists, OuterRef, Subquery, Value
from django.db.models.functions import Cast, Concat

COD_COLLECTION = "COD_COLLECTION"

#: The ledger's code for a courier's cash, its shipment, and the field with the
#: number of the parcel.
COURIERS = (
    ("acs_cod", ("shipping_acs", "AcsShipment"), "voucher_no"),
    ("boxnow_cod", ("shipping_boxnow", "BoxNowShipment"), "parcel_id"),
)


def name_collections_by_their_parcel(apps, schema_editor):
    PaymentTransaction = apps.get_model("order", "PaymentTransaction")
    for provider, shipment_model, number in COURIERS:
        parcel = (
            apps.get_model(*shipment_model)
            .objects.filter(
                **{"order": OuterRef("order_id"), f"{number}__isnull": False}
            )
            .exclude(**{number: ""})
        )
        PaymentTransaction.objects.filter(
            Exists(parcel),
            kind=COD_COLLECTION,
            provider=provider,
            provider_reference=Concat(
                Value("order-"), Cast("order_id", CharField())
            ),
        ).update(provider_reference=Subquery(parcel.values(number)))


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0144_refund_notification_sending_task"),
        ("shipping_acs", "0021_label_printed_at_help_text"),
        ("shipping_boxnow", "0012_locker_compartment_sizes"),
    ]

    operations = [
        migrations.RunPython(
            name_collections_by_their_parcel, migrations.RunPython.noop
        ),
    ]
