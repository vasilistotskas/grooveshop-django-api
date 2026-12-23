"""The database refuses "this product has no identifiers" beside a number.

The release that added the flag (``0078``) obeys this in every write path (the
form's ``clean``, the API's ``ProductWriteSerializer``, the bulk action), so it
is the one ``contract_of`` names. ``0080`` repaired the rows a pod before it
could write.

A plain ``ADD CONSTRAINT``: it scans the table under its lock, and a store's
products are few enough for that to take milliseconds, as the ``SET NOT NULL``
scans of ``0070`` did.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    contract_of = [("product", "0078_product_has_no_identifiers")]

    dependencies = [("product", "0080_clear_no_identifiers_beside_a_number")]

    operations = [
        migrations.AddConstraint(
            model_name="product",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("has_no_identifiers", False),
                    models.Q(("gtin", ""), ("mpn", "")),
                    _connector="OR",
                ),
                name="product_no_identifiers_empty",
            ),
        ),
    ]
