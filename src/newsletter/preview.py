"""A campaign as it would arrive, for the admin's pages."""

from __future__ import annotations

import logging

from django.utils.translation import gettext

from emails.preview import SAMPLE_RECIPIENT, Preview
from emails.recipients import Recipient
from emails.render import render
from emails.types import RenderEnv
from newsletter.blocks import blocks_of
from newsletter.emails import CAMPAIGN
from newsletter.mail import CampaignTextMissing, has_subject
from newsletter.models import NewsletterCampaign

logger = logging.getLogger(__name__)


def preview_campaign(
    campaign: NewsletterCampaign, language: str, *, missing: str
) -> Preview:
    """The campaign rendered in *language*, or *missing* as its error when it
    has no text in that language."""
    env = RenderEnv(
        language=language,
        recipient=Recipient(SAMPLE_RECIPIENT, language),
        is_preview=True,
    )
    try:
        rendered = render(CAMPAIGN, campaign, env)
    except CampaignTextMissing:
        return Preview(subject="", html="", text="", error=missing)
    except Exception:
        # The page must say so, not fail: a product that has no price yet.
        logger.exception(
            "Campaign %s cannot be previewed",
            campaign.pk,
            extra={"campaign_id": campaign.pk},
        )
        return Preview(
            subject="",
            html="",
            text="",
            error=gettext(
                "The email cannot be built now. A product in it may have no "
                "price yet."
            ),
        )
    return Preview(
        subject=rendered.subject, html=rendered.html, text=rendered.text
    )


def preview_unsaved(campaign: NewsletterCampaign, language: str) -> Preview:
    """What is written so far, for the page that is being filled in: a block
    that lacks its text or its choice is left out. Changes *campaign*, which
    is never saved."""
    if not has_subject(campaign, language):
        campaign.set_current_language(language, initialize=True)
        campaign.subject = "-"
    written = [
        block
        for block, read in zip(
            campaign.content["blocks"],
            blocks_of(campaign.content),
            strict=True,
        )
        if not read.is_empty and not read.lacks_text(language)
    ]
    campaign.content = {"blocks": written}
    return preview_campaign(
        campaign,
        language,
        missing=gettext("Nothing is written in this language yet."),
    )
