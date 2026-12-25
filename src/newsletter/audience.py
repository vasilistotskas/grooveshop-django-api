"""Who a campaign may be mailed to, read from the database as it is now.

The law is ``docs/emails/topics.md``: an ACTIVE subscription, confirmed where
its topic asks for it (``UserSubscriptionQuerySet.mailable``), whose address
neither declined the mail nor is suppressed. :func:`readers` applies it to a
whole topic, for the page and for Send; :func:`check` to the recipients of a
batch, before it is built and again right before it is sent.

:func:`audience_of` is what a campaign goes to: the topic's readers, or those
of them who meet every condition of the campaign's ``part``
(``newsletter.part``), never anybody else.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time

from django.conf import settings
from django.db.models import Case, F, Q, QuerySet, When
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext

from core.utils.email import AsciiLower
from core.utils.i18n import store_language
from emails import optout, suppression
from emails.recipients import Recipient, TopicSubscription
from newsletter.emails import CAMPAIGN
from newsletter.models import CampaignRecipient, NewsletterCampaign
from newsletter.part import Part
from order.models import Order
from product.models import ProductCategory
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


def _customers(orders: QuerySet[Order]) -> Q:
    """The subscriptions (:func:`_buyers_among`) of whoever placed *orders*:
    the mailbox written on the order, or that of its account. So a guest who
    opened an account later, with the same address, is one customer."""
    return Q(
        mailbox__in=orders.annotate(mailbox=AsciiLower("email")).values(
            "mailbox"
        )
    ) | Q(
        mailbox__in=orders.filter(user__isnull=False)
        .annotate(mailbox=AsciiLower("user__email"))
        .values("mailbox")
    )


def _placed_since(day: date) -> QuerySet[Order]:
    """The purchases placed on *day* or later, in the store's time."""
    midnight = timezone.make_aware(datetime.combine(day, time.min))
    return Order.objects.purchased().filter(created_at__gte=midnight)


def _purchases(part: Part) -> dict[str, Q]:
    """What each of the part's conditions on purchases asks of a
    subscription. A purchase is ``OrderQuerySet.purchased``, a wholesale
    order included; a line that was refunded in full is none."""
    asked: dict[str, Q] = {}
    bought = _customers(Order.objects.purchased())
    if part.bought is not None:
        asked["bought"] = bought if part.bought else ~bought
    if part.last_from is not None:
        asked["last_from"] = _customers(_placed_since(part.last_from))
    if part.last_before is not None:
        since = _customers(_placed_since(part.last_before))
        asked["last_before"] = bought & ~since
    if part.category is not None:
        branch = ProductCategory.objects.get_queryset_descendants(
            ProductCategory.objects.filter(pk=part.category), include_self=True
        )
        asked["category"] = _customers(
            Order.objects.purchased().filter(
                items__product__category__in=branch,
                items__is_refunded=False,
                items__refunded_quantity__lt=F("items__quantity"),
            )
        )
    return asked


def _buyers_among(topic_id: int, asked: Q) -> set[int]:
    """The topic's subscriptions whose mailbox meets *asked*."""
    address = Case(
        When(user__isnull=False, then=F("user__email")), default=F("email")
    )
    return set(
        UserSubscription.objects.mailable()
        .filter(topic_id=topic_id)
        .annotate(mailbox=AsciiLower(address))
        .filter(asked)
        .values_list("pk", flat=True)
    )


def describe(part: Part) -> dict[str, str]:
    """Each condition of *part* in words, in the language of the person
    reading."""
    words: dict[str, str] = {}
    if part.language is not None:
        name = dict(settings.LANGUAGES).get(part.language, part.language)
        words["language"] = gettext("Reads %(language)s") % {
            "language": str(name)
        }
    if part.bought is not None:
        words["bought"] = (
            gettext("Has bought from the store")
            if part.bought
            else gettext("Has never bought from the store")
        )
    if part.last_from is not None:
        words["last_from"] = gettext("Last bought on %(day)s or later") % {
            "day": date_format(part.last_from)
        }
    if part.last_before is not None:
        words["last_before"] = gettext("Last bought before %(day)s") % {
            "day": date_format(part.last_before)
        }
    if part.category is not None:
        category = ProductCategory.objects.filter(pk=part.category).first()
        words["category"] = (
            gettext("Has bought from a category that was deleted")
            if category is None
            else gettext("Has bought from the category “%(category)s”")
            % {
                "category": category.safe_translation_getter(
                    "name", any_language=True
                )
                or category.slug
            }
        )
    return words


@dataclass(frozen=True, slots=True)
class Condition:
    """One condition of a campaign's part."""

    words: str
    #: How many of the topic's readers meet this one, whatever the others.
    count: int


@dataclass(frozen=True, slots=True)
class Audience:
    """Whom a campaign goes to, if it is sent now."""

    #: Those who meet every condition, each mailbox once.
    readers: list[Reader]
    #: How many the topic has, whom the conditions choose from.
    topic_count: int
    conditions: list[Condition]
    #: Whether a condition names a category that is no more.
    lacks_category: bool

    def languages(self) -> Counter[str]:
        """How many read each language."""
        return Counter(reader.language for reader in self.readers)


def audience_of(campaign: NewsletterCampaign) -> Audience:
    """The topic's :func:`readers` who meet the campaign's conditions."""
    everybody = readers(campaign.topic)
    part = Part.read(campaign.part)
    words = describe(part)
    meets: dict[str, set[int]] = {
        name: _buyers_among(campaign.topic_id, asked)
        for name, asked in _purchases(part).items()
    }
    if part.language is not None:
        meets["language"] = {
            reader.subscription_id
            for reader in everybody
            if reader.language == part.language
        }
    # Counted by reader: a mailbox may have two subscriptions.
    return Audience(
        readers=[
            reader
            for reader in everybody
            if all(reader.subscription_id in ids for ids in meets.values())
        ],
        topic_count=len(everybody),
        conditions=[
            Condition(
                words=words[name],
                count=sum(
                    reader.subscription_id in meets[name]
                    for reader in everybody
                ),
            )
            for name in words
        ],
        lacks_category=(
            part.category is not None
            and not ProductCategory.objects.filter(pk=part.category).exists()
        ),
    )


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
