"""A campaign's way from draft to sent: the one writer of its status.

    DRAFT -> SENDING -> SENT
             SENDING <-> PAUSED
             SENDING, PAUSED -> CANCELLED

A person presses Send, Pause, Continue and Cancel (:func:`start`,
:func:`pause`, :func:`resume`, :func:`cancel`). Whatever else stops a campaign
(:func:`obstacle`, a refusal of the provider's, too many bounces) pauses it
with its reason (:func:`pause_for`), and only Continue starts it again.

Each of them reads the row under its lock, so two people, or a person and the
sender, never act on what the other is changing. ``newsletter.batches`` says
who is in a request, and ``newsletter.delivery`` runs the sender, which these
queue.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext

from core.utils.i18n import store_language
from core.utils.translations import parler_options
from emails.send import is_type_on
from emails.sender import own_sender
from newsletter import audience, batches
from newsletter.emails import CAMPAIGN
from newsletter.mail import has_text
from newsletter.models import (
    CampaignProduct,
    CampaignRecipient,
    NewsletterCampaign,
    PauseReason,
)
from newsletter.readiness import readiness
from tenant import celery as tenant_celery
from tenant import legal_identity
from tenant.membership import bound_tenant
from user.models import SubscriptionTopic
lazy from newsletter import tasks

Status = NewsletterCampaign.Status

#: A run due later than this waits for the sweep, not in the broker.
QUEUED_WITHIN = timedelta(seconds=10)
#: Rows written in one statement when a campaign starts.
WRITE_BATCH = 1000


class Refusal(StrEnum):
    """Why a button did nothing."""

    #: The campaign is not in a state the button is for.
    WRONG_STATUS = "wrong_status"
    #: It was edited after the page that was confirmed.
    CHANGED = "changed"
    #: Something it needs is missing (``newsletter.readiness``).
    NOT_READY = "not_ready"
    #: The store cannot send now (:func:`obstacle`).
    CANNOT_SEND = "cannot_send"
    ANOTHER_SENDING = "another_sending"
    NO_READERS = "no_readers"


class SendRefused(Exception):
    """A button that did nothing: why, and what to tell the person."""

    def __init__(self, refusal: Refusal, message: str) -> None:
        super().__init__(message)
        self.refusal = refusal
        self.message = message


def _wrong_status() -> SendRefused:
    return SendRefused(
        Refusal.WRONG_STATUS,
        gettext("The campaign has moved on since you opened the page."),
    )


def _locked(campaign_id: int) -> NewsletterCampaign:
    return NewsletterCampaign.objects.select_for_update(no_key=True).get(
        pk=campaign_id
    )


def obstacle(campaign: NewsletterCampaign) -> PauseReason | None:
    """What keeps the store from sending *campaign* now, whatever it holds."""
    tenant = bound_tenant()
    if tenant is None or tenant.is_suspended:
        return PauseReason.STORE_SUSPENDED
    if not is_type_on(CAMPAIGN.key):
        return PauseReason.SWITCHED_OFF
    if not own_sender():
        # Never from the platform's shared address: one store's complaints
        # would hurt every store's order mail.
        return PauseReason.NO_DOMAIN
    if legal_identity.missing_disclosure_fields(
        legal_identity.merchant_legal_identity()
    ):
        # The mail names the sender with what they are now.
        return PauseReason.LEGAL_DETAILS
    topic = campaign.topic
    if (
        not topic.is_active
        or topic.category not in SubscriptionTopic.CAMPAIGN_CATEGORIES
    ):
        return PauseReason.TOPIC_CLOSED
    return None


def _another_is_sending() -> str:
    return gettext(
        "Another campaign is being sent. Wait until it ends, or pause it."
    )


def refusals(campaign: NewsletterCampaign) -> list[str]:
    """What :func:`start` would refuse the campaign for now, for the page
    that asks for the second click."""
    found = list(readiness(campaign).blockers)
    reason = obstacle(campaign)
    if reason is not None and reason not in (
        PauseReason.NO_DOMAIN,
        PauseReason.LEGAL_DETAILS,
    ):
        # Those two are among the blockers, with what to do about them.
        found.append(str(reason.label))
    if NewsletterCampaign.objects.filter(status=Status.SENDING).exists():
        found.append(_another_is_sending())
    return found


def _refuse_obstacle(campaign: NewsletterCampaign) -> None:
    if reason := obstacle(campaign):
        raise SendRefused(Refusal.CANNOT_SEND, str(reason.label))


def _save(campaign: NewsletterCampaign, *fields: str) -> None:
    campaign.save(update_fields=[*fields, "updated_at"])


def _queue(campaign_id: int, step: int, *, delay: float = 0) -> None:
    """Queue run *step* of the sender, in *delay* seconds. A message that is
    lost is made up for by the sweep (``tasks.queue_due_campaigns``)."""
    tenant_celery.dispatch_on_commit(
        tasks.send_campaign_batch, [campaign_id, step], countdown=delay
    )


def _begin(campaign: NewsletterCampaign, *fields: str) -> None:
    """Make *campaign* the one the store is sending, due at once."""
    campaign.status = Status.SENDING
    campaign.step += 1
    campaign.next_batch_at = timezone.now()
    try:
        with transaction.atomic():
            _save(campaign, "status", "step", "next_batch_at", *fields)
            _queue(campaign.pk, campaign.step)
    except IntegrityError:
        # The constraint decides, so two that start at once cannot both.
        raise SendRefused(
            Refusal.ANOTHER_SENDING, _another_is_sending()
        ) from None


@transaction.atomic
def start(
    campaign_id: int, *, staff: Any, seen: datetime
) -> NewsletterCampaign:
    """Write down whom the campaign goes to and start sending it.

    *seen* is the ``updated_at`` of the campaign the person confirmed: one
    edited since is not what they agreed to. Its recipients are the topic's
    readers of this moment (``audience.readers``); who subscribes later is
    not among them. One who reads a language the campaign has no text for
    gets the store's main one. Raises :class:`SendRefused`.
    """
    campaign = _locked(campaign_id)
    if campaign.status != Status.DRAFT:
        raise _wrong_status()
    if campaign.updated_at != seen:
        raise SendRefused(
            Refusal.CHANGED,
            gettext(
                "The campaign was changed since you opened the page. Look at "
                "it again before you send it."
            ),
        )
    if blockers := readiness(campaign).blockers:
        raise SendRefused(Refusal.NOT_READY, " ".join(blockers))
    _refuse_obstacle(campaign)
    readers = audience.readers(campaign.topic)
    if not readers:
        raise SendRefused(
            Refusal.NO_READERS,
            gettext("The topic has no subscribers who may get it."),
        )
    written = {
        language
        for language in {reader.language for reader in readers}
        if has_text(campaign, language)
    }
    default = store_language()
    CampaignRecipient.objects.bulk_create(
        (
            CampaignRecipient(
                campaign=campaign,
                subscription_id=reader.subscription_id,
                address_hash=reader.address_hash,
                language=(
                    reader.language if reader.language in written else default
                ),
            )
            for reader in readers
        ),
        batch_size=WRITE_BATCH,
    )
    campaign.sent_by = staff
    campaign.started_at = timezone.now()
    _begin(campaign, "sent_by_id", "started_at")
    return campaign


@transaction.atomic
def pause(campaign_id: int) -> NewsletterCampaign:
    """Stop before the next batch. One that has left is still recorded."""
    campaign = _locked(campaign_id)
    if campaign.status != Status.SENDING:
        raise _wrong_status()
    _pause(campaign, PauseReason.STAFF)
    return campaign


@transaction.atomic
def pause_for(campaign_id: int, reason: PauseReason) -> bool:
    """Pause a campaign that cannot, or must not, go on, and tell the store;
    whether it was being sent."""
    campaign = _locked(campaign_id)
    if campaign.status != Status.SENDING:
        return False
    _pause(campaign, reason)
    tenant_celery.dispatch_on_commit(
        tasks.tell_campaign_paused, [campaign.pk, campaign.step]
    )
    return True


def _pause(campaign: NewsletterCampaign, reason: PauseReason) -> None:
    campaign.status = Status.PAUSED
    campaign.pause_reason = reason
    campaign.next_batch_at = None
    _save(campaign, "status", "pause_reason", "next_batch_at")


@transaction.atomic
def resume(campaign_id: int) -> NewsletterCampaign:
    """Go on where it stopped."""
    campaign = _locked(campaign_id)
    if campaign.status != Status.PAUSED:
        raise _wrong_status()
    _refuse_obstacle(campaign)
    campaign.pause_reason = ""
    _begin(campaign, "pause_reason")
    return campaign


@transaction.atomic
def cancel(campaign_id: int) -> NewsletterCampaign:
    """End it for good. Its waiting recipients are settled by the sender
    (:func:`finish`), after the answer of a request that has already left."""
    campaign = _locked(campaign_id)
    if campaign.status not in (Status.SENDING, Status.PAUSED):
        raise _wrong_status()
    campaign.status = Status.CANCELLED
    campaign.pause_reason = ""
    campaign.step += 1
    campaign.next_batch_at = timezone.now()
    _save(campaign, "status", "pause_reason", "step", "next_batch_at")
    _queue(campaign.pk, campaign.step)
    return campaign


def advance(campaign: NewsletterCampaign, due: datetime) -> bool:
    """End this run of the sender and say when the next is due; False when
    the campaign is no longer being sent, so there is no next. One due within
    :data:`QUEUED_WITHIN` is queued here, a later one by the sweep."""
    step = campaign.step + 1
    moved = NewsletterCampaign.objects.filter(
        pk=campaign.pk, status=Status.SENDING, step=campaign.step
    ).update(step=step, next_batch_at=due)
    if not moved:
        return False
    wait = max(due - timezone.now(), timedelta(0))
    if wait <= QUEUED_WITHIN:
        _queue(campaign.pk, step, delay=wait.total_seconds())
    return True


@transaction.atomic
def finish(campaign_id: int) -> bool:
    """Close a campaign with nobody left to mail, or a cancelled one, whose
    waiting recipients are settled here; whether it is closed now."""
    campaign = _locked(campaign_id)
    if campaign.finished_at is not None:
        return False
    if campaign.status == Status.CANCELLED:
        batches.settle_cancelled(campaign)
    elif campaign.status == Status.SENDING and not (
        campaign.recipients.filter(
            status=CampaignRecipient.Status.PENDING
        ).exists()
    ):
        campaign.status = Status.SENT
    else:
        return False
    campaign.finished_at = timezone.now()
    campaign.next_batch_at = None
    _save(campaign, "status", "finished_at", "next_batch_at")
    return True


@transaction.atomic
def duplicate(
    campaign: NewsletterCampaign, *, staff: Any
) -> NewsletterCampaign:
    """A new draft with the campaign's texts, products and topic."""
    copy = NewsletterCampaign(
        name=campaign.name,
        topic=campaign.topic,
        button_url=campaign.button_url,
    )
    copy.created_by = staff
    texts = parler_options(campaign).root_model
    for text in texts.objects.filter(master=campaign):
        copy.set_current_language(text.language_code)
        for name in parler_options(campaign).get_translated_fields():
            setattr(copy, name, getattr(text, name))
    copy.save()
    for line in campaign.campaign_products.order_by("sort_order", "pk"):
        CampaignProduct.objects.create(
            campaign=copy, product_id=line.product_id
        )
    return copy
