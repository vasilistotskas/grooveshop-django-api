import core.fields.rich_text
from django.db import migrations


class Migration(migrations.Migration):
    """The checkout draws the description as HTML, as it does the
    instructions: the same field class. State only, the column stays."""

    dependencies = [
        ("pay_way", "0037_unique_upload_names"),
    ]

    operations = [
        migrations.AlterField(
            model_name="paywaytranslation",
            name="description",
            field=core.fields.rich_text.RichTextField(blank=True, null=True, verbose_name="Description"),
        ),
    ]
