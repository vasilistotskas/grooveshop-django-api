"""The text, the button and the products of a campaign leave Django's state;
their columns and table stay until the next release, for the one still serving
(``docs/migrations.md``). Each column has a database default, so a campaign
written without them is still accepted.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("newsletter", "0011_message_to_blocks"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.DeleteModel("CampaignProduct"),
                migrations.RemoveField("newslettercampaign", "button_url"),
                migrations.RemoveField(
                    "historicalnewslettercampaign", "button_url"
                ),
                migrations.RemoveField("newslettercampaigntranslation", "body"),
                migrations.RemoveField(
                    "newslettercampaigntranslation", "button_label"
                ),
            ],
        ),
    ]
