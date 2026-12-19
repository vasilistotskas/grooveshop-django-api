"""Each provider team's hold of an address on its own row (django#1130),
second step: ``address_hash`` is no longer unique, so an address can have
one hold per team and scope (``(address_hash, team, scope)``, unique since
``0009_suppression_holds``), each lifted on its own.

Deploy-safe while the release before serves (``docs/migrations.md``):
dropping a unique loosens, and that release (``0009_suppression_holds``)
reads an address's holds with filters and writes a hold with
``get_or_create`` on ``(address_hash, team, scope)``, so the rows this
release writes beside one another break none of its paths. The release
before 0009 wrote by ``address_hash`` alone and must not serve beside this
one: deploy 0009's release first. It also says, in ``team``'s help text,
that the next event takes a hold of unknown team only in its own scope.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("emails", "0009_suppression_holds"),
    ]

    operations = [
        migrations.AlterField(
            model_name="emailsuppression",
            name="address_hash",
            field=models.CharField(max_length=64, verbose_name="Address hash"),
        ),
        migrations.AlterField(
            model_name="emailsuppression",
            name="team",
            field=models.CharField(
                blank=True,
                choices=[
                    ("platform", "The platform's"),
                    ("own", "The store's own"),
                    ("none", "No provider"),
                ],
                db_default="",
                default="",
                help_text=(
                    "The email provider's team whose suppression list holds "
                    "the address, from the endpoint that reported it. No "
                    "provider: a hold of the platform's alone, written when "
                    "the mail server refused a store's test, which only a "
                    "deletion here lifts. Empty: the team is unknown, a hold "
                    "written before holds had teams. A removal at the provider "
                    "by either team lifts it, and the next event about the "
                    "address of its scope gives it that event's team."
                ),
                max_length=16,
                verbose_name="Held by",
            ),
        ),
    ]
