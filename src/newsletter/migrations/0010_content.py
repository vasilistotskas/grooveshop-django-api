"""The message of a campaign as blocks: the column that holds them.

The release still serving deletes and sends campaigns meanwhile, and the next
one no longer knows ``CampaignProduct``: its rows' foreign keys lose their
constraints, or deleting a draft that has some would fail until release N+1
drops the table.
"""

import django.db.models.deletion
from django.db import migrations, models

import newsletter.blocks

REASONS = [
    ("STAFF", "Paused by your team"),
    ("STORE_SUSPENDED", "The store is suspended"),
    ("SWITCHED_OFF", "The newsletter, or its email, is switched off"),
    ("NO_DOMAIN", "The store has no sending domain of its own"),
    ("LEGAL_DETAILS", "The store's legal details are incomplete"),
    ("TOPIC_CLOSED", "Its topic no longer takes campaigns"),
    ("SENDER_REFUSED", "The email provider refused the store's sending setup"),
    ("MONTHLY_QUOTA", "The month's emails are used up at the email provider"),
    ("COUPON", "A coupon it shows can no longer be used"),
    ("CANNOT_BUILD", "The message cannot be built"),
    ("REFUSED", "The email provider refused too many messages"),
    ("BOUNCES", "Too many addresses do not exist"),
    ("COMPLAINTS", "Too many people marked it as spam"),
]


def _content():
    return models.JSONField(
        db_default={"blocks": []},
        default=newsletter.blocks.empty_content,
        validators=[newsletter.blocks.validate_content],
        verbose_name="Message",
    )


def _pause_reason():
    return models.CharField(
        blank=True,
        choices=REASONS,
        db_default="",
        default="",
        max_length=20,
        verbose_name="Why it is paused",
    )


class Migration(migrations.Migration):
    dependencies = [
        ("newsletter", "0009_part_of_topic"),
    ]

    operations = [
        *(
            migrations.AddField(model, "content", _content())
            for model in ("newslettercampaign", "historicalnewslettercampaign")
        ),
        migrations.AddField(
            "newslettercampaign",
            "shown_products",
            models.ManyToManyField(
                blank=True,
                editable=False,
                related_name="+",
                to="product.product",
                verbose_name="Products shown",
            ),
        ),
        *(
            migrations.AlterField(model, "pause_reason", _pause_reason())
            for model in ("newslettercampaign", "historicalnewslettercampaign")
        ),
        migrations.AlterField(
            "campaignproduct",
            "campaign",
            models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="campaign_products",
                to="newsletter.newslettercampaign",
                verbose_name="Campaign",
            ),
        ),
        migrations.AlterField(
            "campaignproduct",
            "product",
            models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="product.product",
                verbose_name="Product",
            ),
        ),
    ]
