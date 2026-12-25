"""Turn each campaign's text, products and button into blocks, in the order
its mail showed them.

Written through ``update``, so nothing else of the campaign moves: not its
``updated_at``, which a Send confirms, nor its history. A campaign that has
blocks is left alone, so a second run changes nothing. An edit the release
still serving makes afterwards is not carried over; a campaign it is sending
goes on from the old columns, which stay until the next release.

A language with a text and no words for the button was mailed without the
button. As blocks it would not be written at all, and a campaign that has left
the draft cannot be edited: one being sent would stop for good. So there the
button becomes a link at the end of the text, in each language that has its
words. A draft keeps the block, and its page names what is missing.
"""

from django.db import migrations
from django.utils.html import format_html

from core.utils.sanitize import has_visible_content

CONFIRMED = ("SCHEDULED", "SENDING", "PAUSED")


def _texts(translations, field, name):
    return {
        each.language_code: {name: getattr(each, field)}
        for each in translations
        if getattr(each, field).strip()
    }


def _block(number, kind, settings, texts):
    return {
        "id": f"part{number}",
        "type": f"{kind}@1",
        "settings": settings,
        "texts": texts,
    }


def to_blocks(apps, schema_editor):
    Campaign = apps.get_model("newsletter", "NewsletterCampaign")
    Translation = apps.get_model("newsletter", "NewsletterCampaignTranslation")
    CampaignProduct = apps.get_model("newsletter", "CampaignProduct")
    for campaign in Campaign.objects.filter(content={"blocks": []}):
        translations = list(Translation.objects.filter(master_id=campaign.pk))
        products = list(
            dict.fromkeys(
                CampaignProduct.objects.filter(campaign_id=campaign.pk)
                .order_by("sort_order", "pk")
                .values_list("product_id", flat=True)
            )
        )
        blocks = []
        body = _texts(translations, "body", "body")
        label = _texts(translations, "button_label", "label")
        # A text emptied in the editor (``<p></p>``) was not mailed, and a link
        # alone must not make it one that is.
        written = {
            language
            for language, texts in body.items()
            if has_visible_content(texts["body"])
        }
        if (
            campaign.status in CONFIRMED
            and campaign.button_url
            and not written <= label.keys()
        ):
            for language in written & label.keys():
                body[language]["body"] += format_html(
                    '<p><a href="{}" rel="noopener noreferrer">{}</a></p>',
                    campaign.button_url,
                    label[language]["label"],
                )
            label = {}
        if body:
            blocks.append(_block(1, "text", {}, body))
        if products:
            blocks.append(
                _block(
                    2, "products", {"products": products[:12], "per_row": 1}, {}
                )
            )
        if campaign.button_url and label:
            blocks.append(
                _block(3, "button", {"url": campaign.button_url}, label)
            )
        if blocks:
            Campaign.objects.filter(pk=campaign.pk).update(
                content={"blocks": blocks}
            )
            campaign.shown_products.set(products[:12])


class Migration(migrations.Migration):
    dependencies = [
        ("newsletter", "0010_content"),
    ]

    operations = [
        migrations.RunPython(to_blocks, migrations.RunPython.noop),
    ]
