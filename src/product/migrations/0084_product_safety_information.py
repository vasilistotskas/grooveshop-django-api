"""The product's warnings and safety information, per language."""

import core.fields.rich_text
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('product', '0083_product_manufacturer'),
    ]

    operations = [
        migrations.AddField(
            model_name='producttranslation',
            name='safety_information',
            field=core.fields.rich_text.RichTextField(blank=True, db_default='', default='', help_text='The warnings and safety instructions printed on the product, on its packaging or in its leaflet, in this language. Leave empty if the product has none.', verbose_name='Warnings and safety information'),
        ),
    ]
