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
from dataclasses import dataclass, field
from datetime import date, datetime, time

from django.conf import settings
from django.db.models import F, QuerySet
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext

from core.utils.email import AsciiLower, fold_mailbox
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
    #: Its address as ``core.utils.email.fold_mailbox`` writes it, never
    #: stored nor logged.
    mailbox: str = field(repr=False)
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
            mailbox=fold_mailbox(row.recipient_email),
            language=row.language
            or (row.user.language_code if row.user else "")
            or default,
        )
        for hashed, row in found.items()
        if hashed not in refused
    ]


def _buyers(orders: QuerySet[Order]) -> set[str]:
    """The mailboxes of whoever placed *orders*: the one written on the order
    and that of its account. So a guest who opened an account later, with the
    same address, is one customer.

    Two queries, joined here: as one, with an OR, PostgreSQL compares every
    reader with every order once the addresses outgrow its ``work_mem``."""
    orders = orders.order_by()
    return {
        mailbox
        for placed, address in (
            (orders, "email"),
            (orders.filter(user__isnull=False), "user__email"),
        )
        for mailbox in placed.annotate(mailbox=AsciiLower(address))
        .values_list("mailbox", flat=True)
        .distinct()
    }


def _placed_since(day: date) -> QuerySet[Order]:
    """The purchases placed on *day* or later, in the store's time."""
    midnight = timezone.make_aware(datetime.combine(day, time.min))
    return Order.objects.purchased().filter(created_at__gte=midnight)


def _bought_from(category_id: int) -> QuerySet[Order]:
    """The purchases with a line of the category, or of one below it, that was
    not refunded in full."""
    return Order.objects.purchased().filter(
        items__product__category__in=(
            ProductCategory.objects.get_queryset_descendants(
                ProductCategory.objects.filter(pk=category_id),
                include_self=True,
            )
        ),
        items__is_refunded=False,
        items__refunded_quantity__lt=F("items__quantity"),
    )


def _meet(part: Part, everybody: list[Reader]) -> dict[str, set[str]]:
    """Who of *everybody* meets each condition of *part*, by mailbox.

    A purchase is ``OrderQuerySet.purchased``, a wholesale order included.
    Whoever refused marketing they did not consent to meets none of the
    conditions on purchases, "never bought" included: being chosen by what
    they bought is such marketing, and a refusal of it holds at any time
    (GDPR, article 21(2) and (3)). The newsletter itself they asked for.
    """
    meets: dict[str, set[str]] = {}
    if part.language is not None:
        meets["language"] = {
            reader.mailbox
            for reader in everybody
            if reader.language == part.language
        }
    if not part.by_purchases:
        return meets
    refused = optout.refused_choosing_by_purchases(
        reader.address_hash for reader in everybody
    )
    chosen_from = {
        reader.mailbox
        for reader in everybody
        if reader.address_hash not in refused
    }
    bought = chosen_from & _buyers(Order.objects.purchased())
    if part.bought is not None:
        meets["bought"] = bought if part.bought else chosen_from - bought
    if part.last_from is not None:
        meets["last_from"] = bought & _buyers(_placed_since(part.last_from))
    if part.last_before is not None:
        meets["last_before"] = bought - _buyers(_placed_since(part.last_before))
    if part.category is not None:
        meets["category"] = bought & _buyers(_bought_from(part.category))
    return meets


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
    #: The topic's readers, whom the conditions choose from.
    everybody: list[Reader]
    conditions: list[Condition]
    #: Whether a condition names a category that is no more.
    lacks_category: bool

    @property
    def topic_count(self) -> int:
        return len(self.everybody)

    def languages(self) -> Counter[str]:
        """How many read each language."""
        return Counter(reader.language for reader in self.readers)


def audience_of(campaign: NewsletterCampaign) -> Audience:
    """The topic's :func:`readers` who meet the campaign's conditions."""
    return audience_among(campaign, readers(campaign.topic))


def audience_among(
    campaign: NewsletterCampaign, everybody: list[Reader]
) -> Audience:
    """:func:`audience_of`, for the topic's readers already read."""
    part = Part.read(campaign.part)
    words = describe(part)
    meets = _meet(part, everybody)
    return Audience(
        readers=[
            reader
            for reader in everybody
            if all(reader.mailbox in who for who in meets.values())
        ],
        everybody=everybody,
        conditions=[
            Condition(words=words[name], count=len(meets[name]))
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

    Whoever refused being chosen by their purchases (:func:`_meet`) after they
    were is left out too.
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
    if Part.read(campaign.part).by_purchases:
        refused |= dict.fromkeys(
            optout.refused_choosing_by_purchases(hashes.values()),
            SkipReason.OPTED_OUT,
        )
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
