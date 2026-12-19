"""Each provider team's hold of an address on its own row (django#1130),
first step: the columns and the constraint that key a hold by
``(address_hash, team, scope)``.

``address_hash`` stays unique in this release: the release before it reads
an address's hold with ``get_or_create(address_hash=...)``, which fails on a
second row, so nothing writes one until that release is gone. The next
release drops the unique (``0010_suppression_holds_per_team``).

Deploy-safe while the old release serves (``docs/migrations.md``): ``team``
has ``db_default=""`` and ``held_since`` is nullable, so the old release's
inserts still work; and the old release writes at most one row per address
(its ``address_hash`` is unique), which the new constraint allows, so it is
a constraint the serving code obeys already (``contract_of`` the old
release's newest migration here). The table holds a handful of rows, so the
constraint is built in place.

``EmailSuppressionRemoval`` keeps when a team last removed an address, so a
suppression event older than the removal, delivered late, cannot suppress
it again.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    contract_of = [("emails", "0007_log_test_sends")]

    dependencies = [
        ("emails", "0008_inbox_notices"),
    ]

    operations = [
        migrations.AddField(
            model_name="emailsuppression",
            name="held_since",
            field=models.DateTimeField(
                blank=True,
                help_text="When the team's latest event of this scope suppressed the address, by the provider's clock. A removal by the same team lifts the hold only when it happened later.",
                null=True,
                verbose_name="Suppressed since",
            ),
        ),
        migrations.AddField(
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
                help_text="The email provider's team whose suppression list holds the address, from the endpoint that reported it. No provider: a hold of the platform's alone, written when the mail server refused a store's test, which only a deletion here lifts. Empty: the team is unknown, a hold written before holds had teams. A removal at the provider by either team lifts it, and the next event about the address whose scope covers it gives it that event's team.",
                max_length=16,
                verbose_name="Held by",
            ),
        ),
        migrations.AddConstraint(
            model_name="emailsuppression",
            constraint=models.UniqueConstraint(
                fields=("address_hash", "team", "scope"),
                name="email_suppression_one_hold_per_team_scope",
            ),
        ),
        migrations.CreateModel(
            name="EmailSuppressionRemoval",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "address_hash",
                    models.CharField(max_length=64, verbose_name="Address hash"),
                ),
                (
                    "team",
                    models.CharField(
                        choices=[
                            ("platform", "The platform's"),
                            ("own", "The store's own"),
                        ],
                        max_length=16,
                        verbose_name="Team",
                    ),
                ),
                ("removed_at", models.DateTimeField(verbose_name="Removed at")),
            ],
            options={
                "verbose_name": "Email suppression removal",
                "verbose_name_plural": "Email suppression removals",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("address_hash", "team"),
                        name="email_suppression_removal_once_per_team",
                    )
                ],
            },
        ),
    ]
