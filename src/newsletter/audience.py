"""Who a campaign may be mailed to, read from the database as it is now.

The law is ``docs/emails/topics.md``: an ACTIVE subscription, confirmed where
its topic asks for it (``UserSubscriptionQuerySet.mailable``), whose address
neither declined the mail nor is suppressed. :func:`readers` applies it to a
whole topic, for the page and for Send; :func:`check` to the recipients of a
batch, before it is built and again right before it is sent.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from core.utils.i18n import store_language
from emails import optout, suppression
from emails.recipients import Recipient, TopicSubscription
from newsletter.emails import CAMPAIGN
from newsletter.models import CampaignRecipient, NewsletterCampaign
from user.models import SubscriptionTopic, UserSubscription

SkipReason = CampaignRecipient.SkipReason


@dataclass(frozen=True, slots=True)
class Reader:
    """One mailbox that may be mailed, by the subscription that says so."""

    subscription_id: int
    address_hash: str
    language: str


def _mailable(topic_id: int) -> dict[str, UserSubscription]:
    """The mailable subscriptions of the topic by mailbox: one for each, the
    account's where a guest's row names the same mailbox."""
    rows = (
        UserSubscription.objects.mailable()
        .filter(topic_id=topic_id)
        .select_related("user")
    )
    found: dict[str, UserSubscription] = {}
    for row in rows.order_by("pk").iterator():
        hashed = optout.address_hash(row.recipient_email)
        if hashed not in found or row.user_id is not None:
            found[hashed] = row
    return found


def _refusals(hashes: Iterable[str]) -> dict[str, SkipReason]:
    """Why each of the addresses that refused, or cannot be written to, gets
    nothing."""
    hashes = list(hashes)
    return {
        **dict.fromkeys(
            suppression.blocked_among(hashes, CAMPAIGN), SkipReason.SUPPRESSED
        ),
        **dict.fromkeys(
            optout.declined_among(hashes, CAMPAIGN), SkipReason.OPTED_OUT
        ),
    }


def readers(topic: SubscriptionTopic) -> list[Reader]:
    """Everybody a campaign on *topic* may be mailed to now, each mailbox
    once, with the language they read: the subscription's own, else the
    account's, else the store's."""
    found = _mailable(topic.pk)
    refused = _refusals(found)
    default = store_language()
    return [
        Reader(
            subscription_id=row.pk,
            address_hash=hashed,
            language=row.language
            or (row.user.language_code if row.user else "")
            or default,
        )
        for hashed, row in found.items()
        if hashed not in refused
    ]


def subscriber_languages(topic: SubscriptionTopic) -> Counter[str]:
    """How many of the topic's :func:`readers` read each language."""
    return Counter(reader.language for reader in readers(topic))


@dataclass(frozen=True, slots=True)
class Checked:
    """What the consents of a batch's recipients say now, by the pk of the
    recipient's row."""

    #: Whom to write to, at which address.
    mailable: dict[int, Recipient]
    #: Why the others get nothing.
    skipped: dict[int, SkipReason]


def check(
    campaign: NewsletterCampaign, rows: Sequence[CampaignRecipient]
) -> Checked:
    """Read again whether each of *rows* may be mailed, and where.

    A row's subscription is read as it is now, so a recipient whose account
    changed its address is written to at the new one. A row whose
    subscription is gone may have been merged into another of its mailbox
    (``claim_guest_subscriptions``): it is looked for among the topic's.
    """
    subscriptions = (
        UserSubscription.objects.mailable()
        .filter(topic_id=campaign.topic_id)
        .select_related("user")
        .in_bulk([row.subscription_id for row in rows if row.subscription_id])
    )
    merged = (
        _mailable(campaign.topic_id)
        if any(row.subscription_id is None for row in rows)
        else {}
    )
    found = {
        row.pk: subscription
        for row in rows
        if (
            subscription := subscriptions.get(row.subscription_id)
            or merged.get(row.address_hash)
        )
    }
    hashes = {
        pk: optout.address_hash(subscription.recipient_email)
        for pk, subscription in found.items()
    }
    refused = _refusals(hashes.values())
    checked = Checked(mailable={}, skipped={})
    for row in rows:
        subscription = found.get(row.pk)
        if subscription is None:
            checked.skipped[row.pk] = SkipReason.NOT_SUBSCRIBED
        elif reason := refused.get(hashes[row.pk]):
            checked.skipped[row.pk] = reason
        else:
            checked.mailable[row.pk] = Recipient(
                address=subscription.recipient_email,
                language=row.language,
                subscription=TopicSubscription(
                    subscription.uuid, subscription.topic_id, row.uuid
                ),
            )
    return checked
