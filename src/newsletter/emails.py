"""The campaign mail, and the notice of a campaign that something paused.
``newsletter.mail`` reads what a campaign holds.

Marketing sent by topic: its recipients are the topic's subscribers, each
named with their subscription by whoever sends it, and its unsubscribe ends
that topic (``docs/emails/sending.md``).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from django import urls
from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop

from core.utils.tenant_urls import get_tenant_api_base_url
from emails import optout
from emails.declare import marketing_email, staff_email
from emails.gates import FeatureGate
from emails.models import EmailLog
from emails.status import Status
from emails.types import MarketingBasis, RenderEnv
from newsletter.blocks import new_block
from newsletter.mail import campaign_context
from newsletter.models import (
    NewsletterCampaign,
    NotStartedReason,
    PauseReason,
)
from product.models import Product
from tenant.credentials import tenant_site_name
from user.models import SubscriptionTopic
lazy from newsletter import outcomes

#: The products a sample shows.
SAMPLE_PRODUCTS = 3
SAMPLE_TEXTS = {
    "el": {
        "subject": "Τα νέα του μήνα",
        "preheader": "Νέα προϊόντα και προσφορές.",
        "body": "<p>Αυτό είναι ένα δείγμα newsletter.</p>",
        "label": "Δείτε τα νέα",
        "topic": "Newsletter",
    },
    "en": {
        "subject": "This month's news",
        "preheader": "New products and offers.",
        "body": "<p>This is a sample newsletter.</p>",
        "label": "See what is new",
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


def _delivered(log: EmailLog) -> None:
    outcomes.record_delivery(log)


def _unsubscribed(mail_uuid: UUID) -> None:
    outcomes.record_unsubscribe(mail_uuid)


def _sample(env: RenderEnv) -> NewsletterCampaign:
    """A made-up campaign showing the store's own newest products, so its
    owner sees the email with their own."""
    topic = SubscriptionTopic(
        slug="newsletter",
        category=SubscriptionTopic.TopicCategory.NEWSLETTER,
    )
    newest = (
        Product.objects.active()
        .filter(effective_price__isnull=False)
        .order_by("-pk")[:SAMPLE_PRODUCTS]
    )

    def texts(name: str, of: str) -> dict[str, dict[str, str]]:
        return {
            language: {name: SAMPLE_TEXTS[language][of]}
            for language, _label in settings.LANGUAGES
        }

    campaign = NewsletterCampaign(
        name="Sample",
        topic=topic,
        content={
            "blocks": [
                new_block("text", texts=texts("body", "body")),
                new_block(
                    "products",
                    settings={
                        "products": list(newest.values_list("pk", flat=True))
                    },
                ),
                new_block(
                    "button",
                    settings={"url": "https://example.com/"},
                    texts=texts("label", "label"),
                ),
            ]
        },
    )
    for language, _label in settings.LANGUAGES:
        sample = SAMPLE_TEXTS[language]
        topic.set_current_language(language)
        topic.name = sample["topic"]
        campaign.set_current_language(language)
        campaign.subject = sample["subject"]
        campaign.preheader = sample["preheader"]
    return campaign


CAMPAIGN = marketing_email(
    "newsletter.campaign",
    basis=MarketingBasis.CONSENT,
    by_topic=True,
    title=_("Newsletter campaign"),
    description=_(
        "A campaign your team wrote, sent to the subscribers of its topic."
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
    on_delivered=_delivered,
    on_unsubscribe=_unsubscribed,
    gates=(FeatureGate(feature="newsletter", label=_("Newsletter feature")),),
)


PAUSED_KEY = "team.campaign_paused"

#: What the store can do about each thing that pauses a campaign: in the
#: mail, and on the dashboard, since a provider that refuses the store's mail
#: refuses this one too.
PAUSE_ADVICE = {
    PauseReason.STORE_SUSPENDED: _(
        "Once your store is active again, open the campaign and press Continue."
    ),
    PauseReason.SWITCHED_OFF: _(
        "Switch the newsletter and its email on again, then press Continue."
    ),
    PauseReason.NO_DOMAIN: _(
        "A newsletter is sent only from a domain of your own. Contact us to "
        "set it up, then press Continue."
    ),
    PauseReason.LEGAL_DETAILS: _(
        "Every newsletter must name its sender: fill in your store's legal "
        "details, then press Continue."
    ),
    PauseReason.TOPIC_CLOSED: _(
        "Make the topic active again, with a newsletter or marketing "
        "category, then press Continue."
    ),
    PauseReason.SENDER_REFUSED: _(
        "Contact us: your sending domain or its key needs a correction. Then "
        "press Continue."
    ),
    PauseReason.MONTHLY_QUOTA: _(
        "Press Continue next month, or contact us for a larger plan. Your "
        "order emails use the same allowance."
    ),
    PauseReason.COUPON: _(
        "Switch the offer on again, or give it a later end or more uses, then "
        "press Continue. If the offer is over, press Cancel."
    ),
    PauseReason.CANNOT_BUILD: _(
        "Contact us: the message could not be prepared, so nobody was sent a "
        "broken one."
    ),
    PauseReason.REFUSED: _(
        "A campaign being sent cannot be changed. If its text or links are at "
        "fault, press Cancel, then Duplicate, and correct the copy; the copy "
        "also goes to whoever got this one. If you do not see what is wrong, "
        "contact us."
    ),
    PauseReason.BOUNCES: _(
        "Those addresses will not be written to again. The email provider can "
        "close an account that writes to many addresses that do not exist, so "
        "continue only if you know where this list comes from."
    ),
    PauseReason.COMPLAINTS: _(
        "Those people will not be written to again. The email provider can "
        "close an account over spam complaints, so think twice before you "
        "press Continue."
    ),
}


NOT_STARTED_KEY = "team.campaign_not_started"

#: What the store can do about each thing that kept a scheduled campaign from
#: starting. It is a draft again, whatever it was.
NOT_STARTED_ADVICE = {
    NotStartedReason.INCOMPLETE: _(
        "Open the campaign: its page says what is missing. Then send it or "
        "schedule it again."
    ),
    NotStartedReason.STORE_SUSPENDED: _(
        "Once your store is active again, send the campaign or schedule it "
        "again."
    ),
    NotStartedReason.SWITCHED_OFF: _(
        "Switch the newsletter and its email on again, then send the campaign "
        "or schedule it again."
    ),
    NotStartedReason.TOPIC_CLOSED: _(
        "Make the topic active again, with a newsletter or marketing "
        "category, or choose another one. Then send the campaign or schedule "
        "it again."
    ),
    NotStartedReason.NO_READERS: _(
        "Choose a topic that has subscribers, then send the campaign or "
        "schedule it again."
    ),
    NotStartedReason.ANOTHER_SENDING: _(
        "One campaign is sent at a time, and this one waited an hour for the "
        "other to end. If its text still holds, send it or schedule it again "
        "once the other has ended."
    ),
    NotStartedReason.MISSED: _(
        "We did not send it late, because its text may no longer hold. If it "
        "does, send it or schedule it again."
    ),
}


def _admin_url(campaign: NewsletterCampaign) -> str:
    return get_tenant_api_base_url() + urls.reverse(
        "admin:newsletter_newslettercampaign_change", args=[campaign.pk]
    )


def _paused(campaign: NewsletterCampaign, env: RenderEnv) -> dict[str, Any]:
    reason = PauseReason(campaign.pause_reason)
    return {
        "site": tenant_site_name(),
        "campaign": str(campaign),
        "reason": reason.label,
        "what_to_do": PAUSE_ADVICE[reason],
        "admin_url": _admin_url(campaign),
    }


def _not_started(
    campaign: NewsletterCampaign, env: RenderEnv
) -> dict[str, Any]:
    reason = NotStartedReason(campaign.not_started_reason)
    return {
        "site": tenant_site_name(),
        "campaign": str(campaign),
        "scheduled_for": campaign.scheduled_for,
        "reason": reason.label,
        "what_to_do": NOT_STARTED_ADVICE[reason],
        "admin_url": _admin_url(campaign),
    }


def _not_started_sample(env: RenderEnv) -> NewsletterCampaign:
    return NewsletterCampaign(
        pk=1,
        name="Sample",
        scheduled_for=timezone.now(),
        not_started_reason=NotStartedReason.INCOMPLETE,
    )


def _paused_sample(env: RenderEnv) -> NewsletterCampaign:
    return NewsletterCampaign(
        pk=1, name="Sample", pause_reason=PauseReason.MONTHLY_QUOTA
    )


staff_email(
    PAUSED_KEY,
    title=_("A newsletter campaign was paused"),
    description=_(
        "Tells your team that a campaign stopped before everybody got it, "
        "why, and what to do."
    ),
    templates="emails/team/campaign_paused",
    subject=gettext_noop("[{site}] The campaign {campaign} is paused"),
    build_context=_paused,
    sample=_paused_sample,
)

staff_email(
    NOT_STARTED_KEY,
    title=_("A scheduled campaign did not start"),
    description=_(
        "Tells your team that a campaign was not sent at its time, why, and "
        "what to do."
    ),
    templates="emails/team/campaign_not_started",
    subject=gettext_noop("[{site}] The campaign {campaign} did not start"),
    build_context=_not_started,
    sample=_not_started_sample,
)
