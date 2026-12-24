"""A campaign as it would arrive, for the admin's preview page."""

from __future__ import annotations

from emails.preview import SAMPLE_RECIPIENT, Preview
from emails.recipients import Recipient
from emails.render import render
from emails.types import RenderEnv
from newsletter.emails import CAMPAIGN
from newsletter.mail import CampaignTextMissing
from newsletter.models import NewsletterCampaign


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
    return Preview(
        subject=rendered.subject, html=rendered.html, text=rendered.text
    )
