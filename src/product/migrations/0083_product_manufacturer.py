"""The product's own manufacturer. The product first, then its history: a save
takes the two tables in that order.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('product', '0082_manufacturer'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='manufacturer',
            field=models.ForeignKey(blank=True, help_text='Leave empty to use the manufacturer of the brand.', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='products', to='product.manufacturer', verbose_name='Manufacturer'),
        ),
        migrations.AddField(
            model_name='historicalproduct',
            name='manufacturer',
            field=models.ForeignKey(blank=True, db_constraint=False, help_text='Leave empty to use the manufacturer of the brand.', null=True, on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to='product.manufacturer', verbose_name='Manufacturer'),
        ),
    ]
