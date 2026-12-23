"""Who makes a brand's products (Regulation (EU) 2023/988 art. 19).

Each table that is read while this runs is altered in a migration of its own
(``0083``, ``0084``), so none holds one table's lock while it waits for
another's: a query that joins the two would deadlock with it.
"""

import core.fields.url
import core.validators.url
import django.contrib.postgres.indexes
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('product', '0081_product_no_identifiers_empty'),
    ]

    operations = [
        migrations.CreateModel(
            name='Manufacturer',
            fields=[
                ('created_at', models.DateTimeField(auto_now_add=True, verbose_name='Created At')),
                ('updated_at', models.DateTimeField(auto_now=True, verbose_name='Updated At')),
                ('id', models.BigAutoField(primary_key=True, serialize=False)),
                ('is_store', models.BooleanField(db_default=False, default=False, help_text="Tick it for goods sold under your store's own name, also when another company makes them for you. Your business details from the store settings are shown, so leave the fields below empty.", verbose_name='This store is the manufacturer')),
                ('name', models.CharField(blank=True, db_default='', default='', help_text="The manufacturer's name, trade name or trade mark.", max_length=255, verbose_name='Name')),
                ('postal_address', models.TextField(blank=True, db_default='', default='', help_text='Street and number, postcode, city and country.', max_length=500, verbose_name='Postal address')),
                ('email', models.EmailField(blank=True, db_default='', default='', max_length=254, verbose_name='Email')),
                ('website', core.fields.url.WebURLField(blank=True, db_default='', default='', help_text='Fill in the email, the web address or both.', validators=[core.validators.url.WebURLValidator(schemes=['http', 'https'])], verbose_name='Web address')),
                ('established_in_eu', models.BooleanField(db_default=False, default=False, help_text='If it is not, the law also asks for the responsible person in the European Union: fill in their details below.', verbose_name='The manufacturer is established in the European Union')),
                ('responsible_name', models.CharField(blank=True, db_default='', default='', help_text="The company in the European Union that answers for the product: usually the importer or the manufacturer's representative. It is printed on the product or its packaging.", max_length=255, verbose_name='Name of the responsible person')),
                ('responsible_postal_address', models.TextField(blank=True, db_default='', default='', help_text='Street and number, postcode, city and country.', max_length=500, verbose_name='Postal address of the responsible person')),
                ('responsible_email', models.EmailField(blank=True, db_default='', default='', max_length=254, verbose_name='Email of the responsible person')),
                ('responsible_website', core.fields.url.WebURLField(blank=True, db_default='', default='', help_text='Fill in the email, the web address or both.', validators=[core.validators.url.WebURLValidator(schemes=['http', 'https'])], verbose_name='Web address of the responsible person')),
            ],
            options={
                'verbose_name': 'Manufacturer',
                'verbose_name_plural': 'Manufacturers',
                'ordering': ['name', 'id'],
                'indexes': [django.contrib.postgres.indexes.BTreeIndex(fields=['created_at'], name='manufacturer_created_at_ix'), django.contrib.postgres.indexes.BTreeIndex(fields=['updated_at'], name='manufacturer_updated_at_ix')],
                'constraints': [models.CheckConstraint(condition=models.Q(models.Q(('is_store', True), ('email', ''), ('name', ''), ('postal_address', ''), ('website', '')), models.Q(('is_store', False), models.Q(('name', ''), _negated=True), models.Q(('postal_address', ''), _negated=True), models.Q(models.Q(('email', ''), _negated=True), models.Q(('website', ''), _negated=True), _connector='OR')), _connector='OR'), name='manufacturer_details_or_store'), models.CheckConstraint(condition=models.Q(models.Q(models.Q(('is_store', True), ('established_in_eu', True), _connector='OR'), ('responsible_email', ''), ('responsible_name', ''), ('responsible_postal_address', ''), ('responsible_website', '')), models.Q(('established_in_eu', False), ('is_store', False), models.Q(('responsible_name', ''), _negated=True), models.Q(('responsible_postal_address', ''), _negated=True), models.Q(models.Q(('responsible_email', ''), _negated=True), models.Q(('responsible_website', ''), _negated=True), _connector='OR')), _connector='OR'), name='manufacturer_responsible_person'), models.UniqueConstraint(condition=models.Q(('is_store', True)), fields=('is_store',), name='manufacturer_one_store_row', violation_error_message='There is already a manufacturer entry for this store. Use that one.')],
            },
        ),
        migrations.AddField(
            model_name='brand',
            name='manufacturer',
            field=models.ForeignKey(blank=True, help_text='Shown on the page of every product of this brand, unless the product names another manufacturer.', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='brands', to='product.manufacturer', verbose_name='Manufacturer'),
        ),
    ]
