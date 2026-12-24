"""The campaign mail. ``newsletter.mail`` reads what it holds.

Marketing sent by topic: its recipients are the topic's subscribers, each
named with their subscription by whoever sends it, and its unsubscribe ends
that topic (``docs/emails/sending.md``).
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop

from emails import optout
from emails.declare import marketing_email
from emails.gates import FeatureGate
from emails.models import EmailLog
from emails.status import Status
from emails.types import MarketingBasis, RenderEnv
from newsletter.mail import campaign_context
from newsletter.models import NewsletterCampaign
from product.models import Product
from user.models import SubscriptionTopic
lazy from newsletter import outcomes

#: The products a sample shows.
SAMPLE_PRODUCTS = 3
SAMPLE_TEXTS = {
    "el": {
        "subject": "Τα νέα του μήνα",
        "preheader": "Νέα προϊόντα και προσφορές.",
        "body": "<p>Αυτό είναι ένα δείγμα newsletter.</p>",
        "button_label": "Δείτε τα νέα",
        "topic": "Newsletter",
    },
    "en": {
        "subject": "This month's news",
        "preheader": "New products and offers.",
        "body": "<p>This is a sample newsletter.</p>",
        "button_label": "See what is new",
        "topic": "Newsletter",
    },
}


def _campaign(campaign: NewsletterCampaign, env: RenderEnv) -> dict[str, Any]:
    subscription = env.recipient.subscription
    if (
        subscription is not None
        and campaign.topic_id is not None  # a sample belongs to no topic
        and subscription.topic_id != campaign.topic_id
    ):
        # The footer would name one topic and the unsubscribe end another.
        raise ValueError(
            f"Campaign {campaign.pk} is for topic {campaign.topic_id}, not "
            f"for topic {subscription.topic_id}."
        )
    return {
        **campaign_context(campaign, env),
        "unsubscribe_url": optout.confirm_url(
            env.recipient, CAMPAIGN, language=env.language
        ),
    }


def _refused(log: EmailLog, reported: Status) -> None:
    outcomes.record_refusal(log, reported)


def _may_have_left(log: EmailLog) -> bool:
    return outcomes.may_have_left(log)


def _sample(env: RenderEnv) -> NewsletterCampaign:
    """A made-up campaign showing the store's own newest products, so its
    owner sees the email with their own."""
    topic = SubscriptionTopic(
        slug="newsletter",
        category=SubscriptionTopic.TopicCategory.NEWSLETTER,
    )
    campaign = NewsletterCampaign(
        name="Sample", topic=topic, button_url="https://example.com/"
    )
    for language, _label in settings.LANGUAGES:
        texts = SAMPLE_TEXTS[language]
        topic.set_current_language(language)
        topic.name = texts["topic"]
        campaign.set_current_language(language)
        for field in ("subject", "preheader", "body", "button_label"):
            setattr(campaign, field, texts[field])
    vars(campaign)["sample_products"] = list(
        Product.objects.active()
        .with_translations()
        .filter(effective_price__isnull=False)
        .order_by("-pk")[:SAMPLE_PRODUCTS]
    )
    return campaign


CAMPAIGN = marketing_email(
    "newsletter.campaign",
    basis=MarketingBasis.CONSENT,
    by_topic=True,
    title=_("Newsletter campaign"),
    description=_(
        "A campaign your team wrote, sent to the confirmed subscribers of its "
        "topic."
    ),
    area="account",
    templates="emails/newsletter/campaign",
    subject=gettext_noop("{subject}"),
    build_context=_campaign,
    sample=_sample,
    # A campaign's send names each subscriber itself, with the subscription
    # its unsubscribe ends.
    recipients=lambda campaign: [],
    on_refusal=_refused,
    may_have_left=_may_have_left,
    gates=(FeatureGate(feature="newsletter", label=_("Newsletter feature")),),
)
