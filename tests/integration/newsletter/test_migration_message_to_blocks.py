"""newsletter/migrations/0011: a campaign written before the blocks shows the
same text, products and button, in the same order."""

from __future__ import annotations

import importlib

import pytest
from django.db import connection
from django_tenants import utils as tenant_utils

from emails.recipients import Recipient
from emails.render import render
from emails.types import RenderEnv
from newsletter.blocks import clean_content
from newsletter.emails import CAMPAIGN
from newsletter.mail import has_text
from newsletter.models import NewsletterCampaign
from tests.integration.newsletter.conftest import campaign_of, shown_product
from tests.utils.migrations import migrate_to

pytestmark = pytest.mark.django_db

migration = importlib.import_module(
    "newsletter.migrations.0011_message_to_blocks"
)
EMPTY = {"blocks": []}


@pytest.fixture
def before():
    """The database and models at ``0010_content``: ``0013`` dropped the old
    columns and table, so roll back inside the test's transaction."""
    with tenant_utils.schema_context("public"):
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        return migrate_to(("newsletter", "0010_content"))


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
    assert set(campaign.shown_products.all()) == {first, second}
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


@pytest.mark.parametrize("status", ["SCHEDULED", "SENDING", "PAUSED"])
def test_one_that_has_left_the_draft_is_still_written_in_each_language(
    before, topic, status
):
    """Its English mail had no button, for want of the words. It cannot be
    edited, so as a block with a text missing it would stop there for good."""
    campaign = _written_before(
        before,
        topic,
        button_url="https://shop.example/offers?a=1&b=2",
        texts={
            "el": ("<p>Γεια</p>", "Δείτε <τα>"),
            "en": ("<p>Hi</p>", ""),
        },
    )
    NewsletterCampaign.objects.filter(pk=campaign.pk).update(status=status)

    migration.to_blocks(before, None)

    campaign = NewsletterCampaign.objects.get(pk=campaign.pk)
    [block] = campaign.content["blocks"]
    assert block["type"] == "text@1"
    assert block["texts"] == {
        "el": {
            "body": "<p>Γεια</p>"
            '<p><a href="https://shop.example/offers?a=1&amp;b=2" '
            'rel="noopener noreferrer">Δείτε &lt;τα&gt;</a></p>'
        },
        "en": {"body": "<p>Hi</p>"},
    }
    assert clean_content(campaign.content) == campaign.content
    assert (has_text(campaign, "el"), has_text(campaign, "en")) == (True, True)


@pytest.mark.parametrize("emptied", ["<p></p>", "<p>&nbsp;</p>"])
def test_a_link_is_no_text_of_its_own(before, topic, emptied):
    """Whoever reads the emptied English got the Greek mail, and still does."""
    campaign = _written_before(
        before,
        topic,
        button_url="https://shop.example/offers",
        texts={"el": ("<p>Γεια</p>", ""), "en": (emptied, "See")},
    )
    NewsletterCampaign.objects.filter(pk=campaign.pk).update(status="SCHEDULED")

    migration.to_blocks(before, None)

    campaign = NewsletterCampaign.objects.get(pk=campaign.pk)
    [block] = campaign.content["blocks"]
    assert block["texts"]["en"] == {"body": emptied}
    assert (has_text(campaign, "el"), has_text(campaign, "en")) == (True, False)


@pytest.mark.parametrize(
    ("status", "english", "written"),
    [
        # Its page names the block, and somebody can fill it in.
        ("DRAFT", "", (True, False)),
        ("SENDING", "See", (True, True)),
    ],
)
def test_a_draft_and_a_button_with_all_its_words_keep_the_block(
    before, topic, status, english, written
):
    campaign = _written_before(
        before,
        topic,
        button_url="https://shop.example/offers",
        texts={"el": ("<p>Γεια</p>", "Δείτε"), "en": ("<p>Hi</p>", english)},
    )
    NewsletterCampaign.objects.filter(pk=campaign.pk).update(status=status)

    migration.to_blocks(before, None)

    campaign = NewsletterCampaign.objects.get(pk=campaign.pk)
    assert [each["type"] for each in campaign.content["blocks"]] == [
        "text@1",
        "button@1",
    ]
    assert (has_text(campaign, "el"), has_text(campaign, "en")) == written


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
