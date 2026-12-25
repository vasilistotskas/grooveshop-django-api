"""The batches of a campaign: who is in the next request, and what an answer
to it means for each of them.

A batch is the PENDING recipients that share a number; the open one is the
lowest. Its number is saved before the request and is part of the request's
idempotency key, so a batch whose answer was lost is sent again under the
same key and the provider sends nobody a second mail. Such a batch is
UNCERTAIN (``attempted_at``). It ends in one of three ways, and never by a
new number:

* the provider takes the repeat: the first request never arrived;
* the provider says the key was used: the first request went out;
* neither within :data:`UNCERTAIN_FOR`: the outcome is unknown, for good.

A batch whose every request was refused has reached nobody. It goes on under a
new number, so under a key of its own: Resend does not say whether it keeps the
key of a request it refused.

``newsletter.sending`` moves the campaign itself. One sender per store runs at
a time, so no two writers work on a batch.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import Max, Min

from emails import optout
from emails.recipients import Recipient
from newsletter import audience
from newsletter.models import CampaignRecipient, NewsletterCampaign

Status = CampaignRecipient.Status
SkipReason = CampaignRecipient.SkipReason

#: Resend keeps an idempotency key for 24 hours
#: (https://resend.com/docs/dashboard/emails/idempotency-keys): past that a
#: repeat would be a second mail. An hour is left for clocks and queues.
UNCERTAIN_FOR = timedelta(hours=23)

#: No request that a recipient was in can have reached the provider.
NOT_ATTEMPTED = {"attempted_at": None, "first_attempt_at": None}


def _pending(campaign_id: int):
    return CampaignRecipient.objects.filter(
        campaign_id=campaign_id, status=Status.PENDING
    )


def _settle(pks: Iterable[int], **values: object) -> None:
    """Write *values* on the recipients still PENDING among *pks*: a bounce
    that came before the answer was recorded is not overwritten."""
    CampaignRecipient.objects.filter(
        pk__in=list(pks), status=Status.PENDING
    ).update(**values)


@dataclass(slots=True)
class Batch:
    campaign: NewsletterCampaign
    number: int
    rows: list[CampaignRecipient]
    #: Whom this request goes to, by the pk of their row (:meth:`consult`).
    to: dict[int, Recipient] = field(default_factory=dict)
    #: An uncertain batch's recipients the repeat leaves out, with why they
    #: get nothing, or None for one who moved to another address: the answer
    #: says whether the first request reached them.
    left_out: dict[int, SkipReason | None] = field(default_factory=dict)

    @property
    def key(self) -> str:
        """The idempotency key of every request for this batch."""
        return f"newsletter/{self.campaign.uuid}/{self.number}"

    @property
    def uncertain(self) -> bool:
        """Whether an earlier request for it may have gone out."""
        return any(row.attempted_at is not None for row in self.rows)

    @property
    def _last_attempt(self) -> datetime | None:
        """When the last request that may have been taken left."""
        return max(
            (row.attempted_at for row in self.rows if row.attempted_at),
            default=None,
        )

    def _in_every_attempt(self) -> list[CampaignRecipient]:
        """The recipients no request of the batch left out: whichever was
        taken, it was with them."""
        last = self._last_attempt
        return [row for row in self.rows if row.attempted_at == last]

    def expired(self, now: datetime) -> bool:
        return any(
            row.first_attempt_at is not None
            and now - row.first_attempt_at >= UNCERTAIN_FOR
            for row in self.rows
        )

    def consult(self) -> None:
        """Read the consents again (``audience.check``) and set :attr:`to`.
        Called before the mail is built and again right before the request,
        so an unsubscribe in between is honoured.

        A recipient who may no longer be mailed is SKIPPED and leaves the
        batch, unless the batch is uncertain: then an earlier request may
        have reached them, and they are only left out of the repeat.
        """
        checked = audience.check(self.campaign, self.rows)
        moved = {
            pk
            for pk, recipient in checked.mailable.items()
            if optout.address_hash(recipient.address)
            != self._row(pk).address_hash
        }
        if self.uncertain:
            self.left_out = {**checked.skipped, **dict.fromkeys(moved)}
            self.to = {
                pk: recipient
                for pk, recipient in checked.mailable.items()
                if pk not in moved
            }
            return
        skipped = dict(checked.skipped)
        for pk in moved:
            if not self._follow(self._row(pk), checked.mailable[pk]):
                skipped[pk] = SkipReason.DUPLICATE
        self._skip(skipped)
        self.rows = [row for row in self.rows if row.pk not in skipped]
        self.to = {row.pk: checked.mailable[row.pk] for row in self.rows}

    def _row(self, pk: int) -> CampaignRecipient:
        return next(row for row in self.rows if row.pk == pk)

    def _follow(self, row: CampaignRecipient, recipient: Recipient) -> bool:
        """Take the recipient's new address, unless its mailbox is in the
        campaign already."""
        hashed = optout.address_hash(recipient.address)
        if CampaignRecipient.objects.filter(
            campaign_id=self.campaign.pk, address_hash=hashed
        ).exists():
            return False
        row.address_hash = hashed
        row.save(update_fields=["address_hash", "updated_at"])
        return True

    def _skip(self, skipped: dict[int, SkipReason]) -> None:
        for reason in set(skipped.values()):
            _settle(
                [pk for pk, why in skipped.items() if why == reason],
                status=Status.SKIPPED,
                skip_reason=reason,
                **NOT_ATTEMPTED,
            )

    def attempt(self, now: datetime) -> None:
        """Say that a request is about to leave. Saved before it does, so a
        worker that dies meanwhile leaves the batch uncertain. Any request
        may be the one that is taken, so the mail counts on the day of the
        last it was in; the first one's time stands beside it, for
        :meth:`expired`. Who is left out of a request falls behind the others
        for good (:meth:`_in_every_attempt`)."""
        _settle(
            [row.pk for row in self.rows if row.first_attempt_at is None],
            first_attempt_at=now,
        )
        _settle(
            [row.pk for row in self._in_every_attempt() if row.pk in self.to],
            attempted_at=now,
        )

    # What the answer means. ``self.rows`` still holds what was known before
    # this request, so :attr:`uncertain` speaks of the earlier ones only.

    @transaction.atomic
    def taken(self, now: datetime) -> None:
        """The provider took this request. A request that left somebody out
        is another one than the first, so taking it says the first never
        arrived: those left out got nothing."""
        _settle(self.to, status=Status.SENT, attempted_at=now)
        self._skip(
            {pk: why for pk, why in self.left_out.items() if why is not None}
        )
        _settle(
            [pk for pk, why in self.left_out.items() if why is None],
            batch=None,
            **NOT_ATTEMPTED,
        )

    @transaction.atomic
    def went_out_before(self) -> list[UUID]:
        """The provider had taken an earlier request under this key, and does
        not say which. Whoever was in all of them got it, those left out only
        now included; one an earlier request left out may not have. Returns
        the uuids of those who got it."""
        got_it = self._in_every_attempt()
        _settle([row.pk for row in got_it], status=Status.SENT)
        self.give_up()
        return [row.uuid for row in got_it]

    def not_taken(self) -> None:
        """The provider refused this request. That says nothing about an
        earlier one, so an uncertain batch is as it was before."""
        if self.uncertain:
            _settle(
                [row.pk for row in self._in_every_attempt()],
                attempted_at=self._last_attempt,
            )
        else:
            _settle(
                [row.pk for row in self.rows],
                batch=_last_number(self.campaign.pk) + 1,
                **NOT_ATTEMPTED,
            )

    @transaction.atomic
    def refused_as_invalid(self) -> bool:
        """The provider refused the request for what is in it. One message
        fails for good; several each become a batch of their own, so only the
        bad one fails. An uncertain batch's outcome stays unknown. Returns
        whether a message was given up as failed."""
        if self.uncertain:
            self.give_up()
            return False
        if len(self.rows) == 1:
            _settle([self.rows[0].pk], status=Status.FAILED, **NOT_ATTEMPTED)
            return True
        free = _last_number(self.campaign.pk) + 1
        for number, row in enumerate(self.rows, start=free):
            _settle([row.pk], batch=number, **NOT_ATTEMPTED)
        return False

    def give_up(self) -> None:
        """Nobody can say whether it went out: never send it again."""
        _settle([row.pk for row in self.rows], status=Status.UNKNOWN)


def _last_number(campaign_id: int) -> int:
    return (
        CampaignRecipient.objects.filter(campaign_id=campaign_id).aggregate(
            last=Max("batch")
        )["last"]
        or 0
    )


def open_batch(campaign: NewsletterCampaign) -> Batch | None:
    """The batch whose turn it is, when one was begun and not settled."""
    begun = _pending(campaign.pk).filter(batch__isnull=False)
    number = begun.aggregate(first=Min("batch"))["first"]
    if number is None:
        return None
    return Batch(campaign, number, list(begun.filter(batch=number)))


def next_batch(campaign: NewsletterCampaign, size: int) -> Batch | None:
    """The batch to send now, of at most *size* messages: the open one, else
    a new one of the recipients who wait. None when nobody does.

    An open batch larger than *size* (the day's limit was lowered) puts the
    rest back to wait. An uncertain one never changes size, because its key
    names one request: its run waits for a day with room for all of it
    (``newsletter.daily.takes_repeat``).
    """
    batch = open_batch(campaign)
    if batch is not None:
        if not batch.uncertain and len(batch.rows) > size:
            _settle([row.pk for row in batch.rows[size:]], batch=None)
            batch.rows = batch.rows[:size]
        return batch
    rows: Sequence[CampaignRecipient] = _pending(campaign.pk)[:size]
    if not rows:
        return None
    number = _last_number(campaign.pk) + 1
    _settle([row.pk for row in rows], batch=number)
    return Batch(campaign, number, list(rows))


@transaction.atomic
def settle_cancelled(campaign: NewsletterCampaign) -> None:
    """End every recipient of a cancelled campaign who is still PENDING."""
    pending = _pending(campaign.pk)
    pending.filter(attempted_at__isnull=False).update(status=Status.UNKNOWN)
    pending.filter(attempted_at__isnull=True).update(
        status=Status.SKIPPED, skip_reason=SkipReason.CANCELLED
    )
