"""newsletter/migrations/0011: a campaign written before the blocks shows the
same text, products and button, in the same order."""

from __future__ import annotations

import importlib

import pytest
from django.db import connection
from django.db.migrations.loader import MigrationLoader

from emails.recipients import Recipient
from emails.render import render
from emails.types import RenderEnv
from newsletter.blocks import clean_content
from newsletter.emails import CAMPAIGN
from newsletter.models import NewsletterCampaign
from tests.integration.newsletter.conftest import campaign_of, shown_product

pytestmark = pytest.mark.django_db

migration = importlib.import_module(
    "newsletter.migrations.0011_message_to_blocks"
)
EMPTY = {"blocks": []}


@pytest.fixture
def before():
    """The models as the migration sees them: the old columns are still in
    the database until the next release."""
    return (
        MigrationLoader(connection)
        .project_state([("newsletter", "0010_content")])
        .apps
    )


def _written_before(before, topic, *products, button_url="", texts):
    campaign = campaign_of(topic, content=EMPTY)
    Old = before.get_model("newsletter", "NewsletterCampaign")
    Text = before.get_model("newsletter", "NewsletterCampaignTranslation")
    Line = before.get_model("newsletter", "CampaignProduct")
    Old.objects.filter(pk=campaign.pk).update(button_url=button_url)
    for language, (body, label) in texts.items():
        Text.objects.filter(
            master_id=campaign.pk, language_code=language
        ).update(body=body, button_label=label)
    for place, product in enumerate(products):
        Line.objects.create(
            campaign_id=campaign.pk, product_id=product.pk, sort_order=place
        )
    return campaign


def test_text_products_and_button_become_blocks_in_that_order(before, topic):
    first, second = (
        shown_product(campaign_of(topic), pk) for pk in (700_001, 700_002)
    )
    campaign = _written_before(
        before,
        topic,
        second,
        first,
        button_url="https://shop.example/offers",
        texts={
            "el": ("<p>Γεια</p>", "Δείτε"),
            "en": ("<p>Hi</p>", "See"),
        },
    )
    seen = campaign.updated_at

    for _run in range(2):
        migration.to_blocks(before, None)

        campaign = NewsletterCampaign.objects.get(pk=campaign.pk)
        assert campaign.content == {
            "blocks": [
                {
                    "id": "part1",
                    "type": "text@1",
                    "settings": {},
                    "texts": {
                        "el": {"body": "<p>Γεια</p>"},
                        "en": {"body": "<p>Hi</p>"},
                    },
                },
                {
                    "id": "part2",
                    "type": "products@1",
                    "settings": {
                        "products": [second.pk, first.pk],
                        "per_row": 1,
                    },
                    "texts": {},
                },
                {
                    "id": "part3",
                    "type": "button@1",
                    "settings": {"url": "https://shop.example/offers"},
                    "texts": {"el": {"label": "Δείτε"}, "en": {"label": "See"}},
                },
            ]
        }
    # What a Send confirms has not moved, and a save changes nothing.
    assert campaign.updated_at == seen
    assert clean_content(campaign.content) == campaign.content
    env = RenderEnv(language="en", recipient=Recipient("a@b.example", "en"))
    html = render(CAMPAIGN, campaign, env).html
    places = [
        html.index(part)
        for part in ("<p>Hi</p>", "700002", "700001", "/offers", ">See<")
    ]
    assert places == sorted(places)


def test_what_the_mail_did_not_show_makes_no_block(before, topic):
    unnamed = _written_before(
        before,
        topic,
        button_url="https://shop.example/offers",
        texts={"el": ("", ""), "en": ("", "")},
    )
    unlinked = _written_before(
        before, topic, texts={"el": ("<p>Α</p>", "Δείτε")}
    )

    migration.to_blocks(before, None)

    assert NewsletterCampaign.objects.get(pk=unnamed.pk).content == EMPTY
    assert [
        each["type"]
        for each in NewsletterCampaign.objects.get(pk=unlinked.pk).content[
            "blocks"
        ]
    ] == ["text@1"]


def test_a_draft_with_old_product_rows_can_still_be_deleted(before, topic):
    """Nothing in the code knows those rows any more, and their table stays
    until the next release."""
    product = shown_product(campaign_of(topic), 700_001)
    campaign = _written_before(before, topic, product, texts={})

    campaign.delete()

    connection.check_constraints()
