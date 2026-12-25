"""One run of the sender: the next batch of a campaign, and what the mail
provider's answer to it means.

``newsletter.tasks.send_campaign_batch`` runs it, once for each batch, and
each run says when the next is due. ``newsletter.batches`` says who is in the
batch, ``newsletter.sending`` moves the campaign and ``emails.send`` posts it.
The table of every case is ``docs/newsletter.md``.
"""

from __future__ import annotations

import logging
import smtplib
import socket
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import Enum, auto
from http import HTTPStatus

import requests
from django import db
from django.db import transaction
from django.utils import timezone

from core.db.locks import LockWaitRanOut, held_across_calls
from core.retry import (
    TRANSIENT_ERRORS,
    is_permanent_smtp_failure,
    is_sending_credentials_refused,
    smtp_codes,
)
from emails import log, resend, transport
from emails.models import EmailProvider
from emails.recipients import Recipient
from emails.resend import ResendNotConfigured
from emails.send import build_message, send_batch
from emails.transport import Message
from newsletter import batches, daily, outcomes, sending
from newsletter.batches import Batch
from newsletter.emails import CAMPAIGN
from newsletter.mail import CouponGone, one_batch
from newsletter.models import (
    CampaignRecipient,
    NewsletterCampaign,
    PauseReason,
)

logger = logging.getLogger(__name__)

Status = NewsletterCampaign.Status

#: Between two requests, so that the store's other mail and the worker's
#: other tasks run in between (Resend takes 10 requests a second from a team,
#: https://resend.com/docs/api-reference/rate-limit).
PAUSE = timedelta(seconds=2)
#: After a fault that passes: an unanswered request, a busy provider.
RETRY_IN = timedelta(minutes=1)
#: Every so many messages refused one by one, the campaign stops: the fault
#: is then hardly the addresses'.
REFUSED_STOPS_EVERY = 10


class Answer(Enum):
    """What an error says about the request it answers."""

    #: Nothing: it may have been accepted.
    LOST = auto()
    #: Not accepted, and the same may be accepted in a minute.
    BUSY = auto()
    DAILY_QUOTA = auto()
    MONTHLY_QUOTA = auto()
    #: Not accepted, because of the store's sending setup.
    SETUP = auto()
    #: Not accepted, because of a message in it.
    INVALID = auto()


def read_answer(error: Exception) -> Answer | None:
    """The answer in *error*, or None for one that is no answer of a mail
    provider's: a fault of ours, raised as it is."""
    if isinstance(error, ResendNotConfigured) or (
        is_sending_credentials_refused(error)
    ):
        return Answer.SETUP
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return _read_http(error.response)
    if isinstance(error, requests.RequestException):
        return Answer.LOST
    if isinstance(error, smtplib.SMTPException | OSError):
        return _read_smtp(error)
    if isinstance(error, ValueError):
        # The mail backend refuses an address or a header it cannot write
        # (``emails.transport``).
        return Answer.INVALID
    return None


def _read_http(response: requests.Response) -> Answer:
    name = resend.error_name(response)
    match response.status_code:
        case HTTPStatus.TOO_MANY_REQUESTS:
            return {
                resend.DAILY_QUOTA: Answer.DAILY_QUOTA,
                resend.MONTHLY_QUOTA: Answer.MONTHLY_QUOTA,
            }.get(name, Answer.BUSY)
        case HTTPStatus.CONFLICT:
            # The earlier request is still being handled: its answer is not
            # known, and this one is not it.
            return (
                Answer.LOST if name == resend.KEY_IN_PROGRESS else Answer.BUSY
            )
        case HTTPStatus.BAD_REQUEST | HTTPStatus.UNPROCESSABLE_ENTITY:
            return Answer.INVALID
        case HTTPStatus.REQUEST_TIMEOUT:
            return Answer.LOST
        case status if 400 <= status < 500:
            return Answer.SETUP
    return Answer.LOST


def _read_smtp(error: Exception) -> Answer:
    if isinstance(
        error,
        ConnectionRefusedError | socket.gaierror | smtplib.SMTPConnectError,
    ):
        return Answer.BUSY  # it was never reached
    if not smtp_codes(error):
        return Answer.LOST
    if not is_permanent_smtp_failure(error):
        return Answer.BUSY
    if isinstance(error, smtplib.SMTPSenderRefused):
        return Answer.SETUP
    return Answer.INVALID


def run(campaign_id: int, step: int) -> str:
    """Send the campaign's next batch, if run number *step* is still due;
    what it did, for the task's log.

    One run per store at a time. A copy of this one (a message delivered
    twice, the sweep's) waits for it, then finds another ``step``; one that
    waited too long leaves what is due to the sweep.
    """
    lock = f"newsletter:sending:{db.connection.schema_name}"
    try:
        with held_across_calls(lock):
            return _run_step(campaign_id, step)
    except LockWaitRanOut:
        return "another run is at work"


def _run_step(campaign_id: int, step: int) -> str:
    campaign = NewsletterCampaign.objects.filter(
        pk=campaign_id, step=step
    ).first()
    if campaign is None:
        return "stale"
    if campaign.status == Status.CANCELLED:
        return "closed" if sending.finish(campaign.pk) else "stale"
    if campaign.status != Status.SENDING:
        return "not sending"
    now = timezone.now()
    if campaign.next_batch_at is None or (campaign.next_batch_at > now + PAUSE):
        return "not due"
    return _run(campaign, now)


def _run(campaign: NewsletterCampaign, now: datetime) -> str:
    if reason := sending.obstacle(campaign):
        return _stop(campaign, reason)
    batch = batches.open_batch(campaign)
    uncertain = batch is not None and batch.uncertain
    if (
        batch is not None
        and uncertain
        and (batch.expired(now) or not transport.recognises_repeats())
    ):
        batch.give_up()
        return _go_on(campaign, now, "outcome unknown")
    if (
        batch is not None
        and uncertain
        and not daily.takes_repeat(
            (row.attempted_at for row in batch.rows), now
        )
    ):
        return _go_on(campaign, daily.goes_on_at(now), "day's limit reached")
    room = daily.room(now)
    if room == 0 and not uncertain and _anybody_waits(campaign):
        return _go_on(campaign, daily.goes_on_at(now), "day's limit reached")
    size = transport.batch_limit()
    batch = batches.next_batch(
        campaign, size if room is None else min(size, room)
    )
    if batch is None:
        sending.finish(campaign.pk)
        return "sent"

    built: dict[int, tuple[Recipient, Message]] = {}
    batch.consult()
    try:
        with one_batch():
            _build(batch, built)
            # Building a hundred mails takes a while: the consents are read
            # once more, and only who still wants it is in the request.
            batch.consult()
            _build(batch, built)
    except TRANSIENT_ERRORS:
        raise
    except CouponGone:
        return _stop(campaign, PauseReason.COUPON)
    except Exception:
        logger.exception(
            "Campaign %s cannot be built",
            campaign.pk,
            extra={"campaign_id": campaign.pk},
        )
        return _stop(campaign, PauseReason.CANNOT_BUILD)
    if not batch.to:
        if uncertain:
            batch.give_up()
        return _go_on(campaign, now, "nobody left in the batch")
    if not _reserve(campaign, batch):
        return "stopped meanwhile"
    return _post(campaign, batch, built)


def _anybody_waits(campaign: NewsletterCampaign) -> bool:
    return campaign.recipients.filter(
        status=CampaignRecipient.Status.PENDING
    ).exists()


@transaction.atomic
def _reserve(campaign: NewsletterCampaign, batch: Batch) -> bool:
    """Say that the batch's request leaves now, unless somebody pressed Pause
    or Cancel while the mails were built. Under the campaign's lock, which
    those take too: once one of them said that it stopped, no request that it
    did not find on its way follows."""
    if (
        NewsletterCampaign.objects.select_for_update(no_key=True)
        .filter(pk=campaign.pk, status=Status.SENDING, step=campaign.step)
        .first()
        is None
    ):
        return False
    batch.attempt(timezone.now())
    return True


def _build(batch: Batch, built: dict[int, tuple[Recipient, Message]]) -> None:
    """Build the mail of each recipient that has none yet for the address and
    subscription they have now."""
    for pk, recipient in batch.to.items():
        if pk not in built or built[pk][0] != recipient:
            built[pk] = (
                recipient,
                build_message(CAMPAIGN, batch.campaign, recipient),
            )


def _post(
    campaign: NewsletterCampaign,
    batch: Batch,
    built: dict[int, tuple[Recipient, Message]],
) -> str:
    refs = {row.pk: row.uuid for row in batch.rows}
    messages: dict[uuid.UUID, tuple[Recipient, Message]] = {
        refs[pk]: built[pk] for pk in batch.to
    }
    try:
        sent = send_batch(CAMPAIGN, messages, key=batch.key)
    except Exception as error:
        answer = read_answer(error)
        if answer is None:
            raise
        logger.warning(
            "Campaign %s, batch %s: %s (%s)",
            campaign.pk,
            batch.number,
            answer.name,
            log.describe_failure(error),
            extra={"campaign_id": campaign.pk, "batch": batch.number},
        )
        return _HANDLERS[answer](campaign, batch, error)
    now = timezone.now()
    if sent:
        batch.taken(now)
    else:
        log.mark_taken(batch.went_out_before(), EmailProvider.RESEND)
    if reason := outcomes.judge_batch(campaign.pk, batch.number):
        return f"paused: {reason}"
    return _go_on(campaign, now + PAUSE, "batch sent")


def _lost(campaign: NewsletterCampaign, batch: Batch, error: Exception) -> str:
    if not transport.recognises_repeats():
        batch.give_up()
        return _go_on(campaign, timezone.now() + PAUSE, "outcome unknown")
    return _go_on(campaign, timezone.now() + RETRY_IN, "no answer")


def _busy(campaign: NewsletterCampaign, batch: Batch, error: Exception) -> str:
    batch.not_taken()
    return _go_on(campaign, timezone.now() + RETRY_IN, "provider busy")


def _daily_quota(
    campaign: NewsletterCampaign, batch: Batch, error: Exception
) -> str:
    batch.not_taken()
    return _go_on(
        campaign, daily.goes_on_at(timezone.now()), "provider's day used up"
    )


def _monthly_quota(
    campaign: NewsletterCampaign, batch: Batch, error: Exception
) -> str:
    batch.not_taken()
    return _stop(campaign, PauseReason.MONTHLY_QUOTA)


def _setup(campaign: NewsletterCampaign, batch: Batch, error: Exception) -> str:
    batch.not_taken()
    # The store cannot put its key or its domain right: we do.
    logger.error(
        "Campaign %s: the provider refused the store's sending setup",
        campaign.pk,
        extra={"campaign_id": campaign.pk},
    )
    return _stop(campaign, PauseReason.SENDER_REFUSED)


def _invalid(
    campaign: NewsletterCampaign, batch: Batch, error: Exception
) -> str:
    if batch.refused_as_invalid():
        log.mark_refused(batch.rows[0].uuid, error)
        failed = campaign.recipients.filter(
            status=CampaignRecipient.Status.FAILED
        ).count()
        if failed % REFUSED_STOPS_EVERY == 0:
            return _stop(campaign, PauseReason.REFUSED)
    return _go_on(campaign, timezone.now() + PAUSE, "refused as invalid")


_HANDLERS: dict[Answer, Callable[[NewsletterCampaign, Batch, Exception], str]]
_HANDLERS = {
    Answer.LOST: _lost,
    Answer.BUSY: _busy,
    Answer.DAILY_QUOTA: _daily_quota,
    Answer.MONTHLY_QUOTA: _monthly_quota,
    Answer.SETUP: _setup,
    Answer.INVALID: _invalid,
}


def _stop(campaign: NewsletterCampaign, reason: PauseReason) -> str:
    sending.pause_for(campaign.pk, reason)
    return f"paused: {reason}"


def _go_on(campaign: NewsletterCampaign, due: datetime, did: str) -> str:
    sending.advance(campaign, due)
    return did
