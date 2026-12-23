"""A product that holds a GTIN or an MPN does not declare it has none.

The form, the API and the bulk action refuse the two together since the
release that added the flag (``0078``). A pod of the release before it, which
did not know the flag, could write a number on a flagged product while that
one rolled out. The number is a fact somebody typed, so the flag goes. ``0081``
then adds the constraint. A second run finds nothing to change.

``update`` and not ``save``: no price changes, and the feed already answered
false for these rows.
"""

from django.db import migrations


def clear_the_declaration(apps, schema_editor):
    Product = apps.get_model("product", "Product")
    Product.objects.filter(has_no_identifiers=True).exclude(
        gtin="", mpn=""
    ).update(has_no_identifiers=False)


class Migration(migrations.Migration):
    dependencies = [("product", "0079_unique_upload_names")]

    operations = [
        migrations.RunPython(clear_the_declaration, migrations.RunPython.noop),
    ]
