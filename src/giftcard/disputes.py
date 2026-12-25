"""The disputes of a gift card purchase's payment, and the hold they put on its
cards (``docs/order/withdrawal.md`` §7.6, "A dispute").

The one writer of :class:`~giftcard.models.GiftCardDispute` and of the
purchase's summary of them (``dispute_status``, ``disputed_at``). Each dispute
keeps its own standing, because a payment can have several at once and their
reports arrive in any order. The cards pay again only when none is open
(``GiftCard.is_on_hold``), and one that is lost voids them for good.

:func:`open_dispute`, :func:`win_dispute` and :func:`lose_dispute` are called
with the purchase row locked, by what the provider reports.
:func:`close_by_staff` is for a report that never came.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from giftcard.emails import GiftCardReversalReason
from giftcard.enum import GiftCardDisputeStatus
from giftcard.models import GiftCardDispute, GiftCardPurchase
from giftcard.services import GiftCardService
from giftcard.withdrawals import GiftCardWithdrawalService
from order.enum.dispute import DisputeReading
from order.exceptions import PaymentStatusUnavailableError
from order.payments import payment
from tenant.staff_actors import staff_id

logger = logging.getLogger(__name__)

Status = GiftCardDisputeStatus


class GiftCardDisputeError(Exception):
    """Staff cannot close the dispute as asked."""

    def __init__(self, message: StrOrPromise) -> None:
        super().__init__(message)
        self.message = message


# ── what the provider reports ──────────────────────────────────────


def open_dispute(
    purchase: GiftCardPurchase,
    dispute_id: str,
    *,
    read_at: datetime | None = None,
) -> bool:
    """A dispute of the payment is open: put the cards on hold and tell staff,
    once per dispute. Nothing is voided yet: until the dispute is lost the
    money is still the merchant's to defend. Returns whether staff were told.

    *read_at* is when the provider was asked how the payment stands (Viva,
    which numbers a payment's disputes alike): one it shows open after we
    closed it is then a new round. Without it the report is a notice that can
    be late, and a dispute already known stays as it is.
    """
    dispute = _known(purchase, dispute_id)
    if dispute is None:
        dispute = GiftCardDispute(purchase=purchase, dispute_id=dispute_id)
    elif not _is_new_round(dispute, read_at):
        return False
    dispute.status = Status.OPEN
    dispute.opened_at = timezone.now()
    dispute.closed_at = dispute.closed_by_id = None
    dispute.close_reason = dispute.provider_said = ""
    dispute.save()
    _summarise(purchase)
    logger.error("Payment for gift card purchase %s is DISPUTED", purchase.uuid)
    GiftCardService.send_reversal_alert(
        purchase,
        GiftCardReversalReason.DISPUTED,
        GiftCardWithdrawalService.awaited(purchase),
    )
    return True


def _is_new_round(dispute: GiftCardDispute, read_at: datetime | None) -> bool:
    if read_at is None or dispute.status != Status.WON:
        return False
    if dispute.closed_at is None or dispute.closed_at >= read_at:
        # Closed after the provider was asked: the answer is the old one.
        return False
    # Staff closed it although the provider showed it open, and it still
    # does: the same round, decided.
    return dispute.provider_said != DisputeReading.OPEN


def lose_dispute(purchase: GiftCardPurchase, dispute_id: str) -> str:
    """A dispute of the payment was lost, or the buyer's bank claimed it
    back: the payment is reversed for good, whatever was recorded before.
    Returns the outcome of ``GiftCardService.reverse_purchase``."""
    dispute = _known(purchase, dispute_id) or GiftCardDispute(
        purchase=purchase, dispute_id=dispute_id
    )
    if dispute.status == Status.WON:
        # The provider's word, not that of whoever recorded the win.
        dispute.closed_by_id = None
        dispute.close_reason = dispute.provider_said = ""
    _close(dispute, Status.LOST)
    _summarise(purchase)
    return GiftCardService.reverse_purchase(purchase)


def win_dispute(
    purchase: GiftCardPurchase,
    dispute_id: str,
    *,
    read_at: datetime | None = None,
) -> bool:
    """A dispute closed without taking the payment. Once no other is open the
    cards can pay again, and what staff were told not to pay meanwhile is
    asked for again. Returns whether it stood open.

    *read_at*, as for :func:`open_dispute`: a dispute opened after the
    provider was asked is not closed by that answer.
    """
    dispute = _known(purchase, dispute_id)
    if dispute is None:
        # Its notice of opening is late, and then changes nothing.
        dispute = GiftCardDispute(purchase=purchase, dispute_id=dispute_id)
    elif dispute.status == Status.LOST:
        _tell_staff_were_wrong(purchase, dispute)
        return False
    elif dispute.status == Status.WON:
        _note_agreement(dispute, read_at)
        return False
    elif (
        read_at is not None
        and dispute.opened_at is not None
        and dispute.opened_at >= read_at
    ):
        return False
    was_open = dispute.status == Status.OPEN
    _close(dispute, Status.WON)
    _summarise(purchase)
    return was_open


def _note_agreement(dispute: GiftCardDispute, read_at: datetime | None) -> None:
    """The provider no longer shows open a dispute that staff closed while it
    did: one it shows open from now on is a new round
    (:func:`_is_new_round`)."""
    if dispute.provider_said != DisputeReading.OPEN or (
        read_at is not None
        and dispute.closed_at is not None
        and dispute.closed_at >= read_at
    ):
        return
    dispute.provider_said = DisputeReading.WON
    dispute.save(update_fields=["provider_said", "updated_at"])


def is_known_unlost(purchase: GiftCardPurchase, dispute_id: str) -> bool:
    """Whether the dispute is recorded, open or closed without a loss."""
    return purchase.disputes.filter(
        dispute_id=dispute_id, status__in=(Status.OPEN, Status.WON)
    ).exists()


# ── what staff record ──────────────────────────────────────────────


def read_from_provider(dispute: GiftCardDispute) -> DisputeReading:
    """How the provider says *dispute* stands now. An HTTP call: never under a
    lock."""
    purchase = dispute.purchase
    if payment.get_payment_provider_class(purchase.provider_code) is None:
        return DisputeReading.UNREADABLE
    try:
        disputes = payment.get_payment_provider(
            purchase.provider_code
        ).read_disputes(purchase.provider_transaction_id or purchase.payment_id)
    except PaymentStatusUnavailableError, ImproperlyConfigured:
        return DisputeReading.UNREADABLE
    return disputes.get(dispute.dispute_id, DisputeReading.NONE)


#: What the provider can say that makes an end staff record untrue.
CONTRADICTS = {
    Status.WON: frozenset({DisputeReading.LOST}),
    Status.LOST: frozenset({DisputeReading.WON, DisputeReading.NONE}),
}


@transaction.atomic
def close_by_staff(
    dispute: GiftCardDispute,
    *,
    outcome: GiftCardDisputeStatus,
    reason: str,
    provider_said: DisputeReading,
    user,
) -> None:
    """Staff record how *dispute* ended, for a provider's report that never
    came: the same effects as the report itself. *provider_said* is what
    :func:`read_from_provider` answered just before.

    Refused when the provider says otherwise, and when the dispute is not open
    any more. A provider that still shows it open does not stop them: that is
    recorded with who closed it and why.
    """
    if provider_said in CONTRADICTS[outcome]:
        raise GiftCardDisputeError(
            _(
                "Your payment provider says something else about this "
                "dispute, so it cannot be recorded like this. Its state "
                "there: %(state)s."
            )
            % {"state": provider_said.label}
        )
    purchase = GiftCardPurchase.objects.select_for_update().get(
        pk=dispute.purchase_id
    )
    locked = purchase.disputes.get(pk=dispute.pk)
    if locked.status != Status.OPEN or locked.opened_at != dispute.opened_at:
        raise GiftCardDisputeError(
            _("This dispute changed meanwhile. Open the dialog again.")
        )
    locked.closed_by_id = staff_id(user)
    locked.close_reason = reason
    locked.provider_said = provider_said
    _close(locked, outcome)
    logger.warning(
        "Staff %s recorded dispute %s of gift card purchase %s as %s "
        "(provider: %s)",
        locked.closed_by_id,
        locked.pk,
        purchase.uuid,
        outcome,
        provider_said,
    )
    _summarise(purchase)
    if outcome == Status.LOST:
        GiftCardService.reverse_purchase(purchase)


# ── internals ──────────────────────────────────────────────────────


def _known(
    purchase: GiftCardPurchase, dispute_id: str
) -> GiftCardDispute | None:
    return purchase.disputes.filter(dispute_id=dispute_id).first()


def _close(dispute: GiftCardDispute, status: GiftCardDisputeStatus) -> None:
    dispute.status = status
    dispute.closed_at = timezone.now()
    dispute.save()


def _summarise(purchase: GiftCardPurchase) -> None:
    """Bring the purchase in line with its disputes, and its cards with the
    hold that begins or ends.

    The cards are locked after a hold is written, as order creation locks
    them before it reads it: an order being placed with one is waited for and
    counted as spent, and the next one finds the hold.
    """
    before = purchase.dispute_status
    stand = set(purchase.disputes.values_list("status", flat=True))
    purchase.dispute_status = next(
        status
        for status in (Status.LOST, Status.OPEN, Status.WON)
        if status in stand
    )
    held, holds = before == Status.OPEN, purchase.dispute_status == Status.OPEN
    if holds and not held:
        purchase.disputed_at = timezone.now()
    purchase.save(update_fields=["dispute_status", "disputed_at"])
    if holds and not held:
        GiftCardWithdrawalService.lock_cards(purchase)
    elif held and purchase.dispute_status == Status.WON:
        _give_back_held_time(purchase)
        _ask_for_what_waited(purchase)


def _give_back_held_time(purchase: GiftCardPurchase) -> None:
    """Move the expiry of the purchase's cards on by the time they were on
    hold, when nobody could spend them. Not of one that had expired before,
    nor for a hold with no recorded start (of a release that held nothing)."""
    if purchase.disputed_at is None:
        return
    held = timezone.now() - purchase.disputed_at
    for card in GiftCardWithdrawalService.lock_cards(purchase):
        if (
            card.expires_at is not None
            and card.expires_at > purchase.disputed_at
        ):
            card.expires_at += held
            card.save(update_fields=["expires_at"])


def _ask_for_what_waited(purchase: GiftCardPurchase) -> None:
    awaited = GiftCardWithdrawalService.awaited(purchase)
    if awaited <= 0:
        return
    statement = GiftCardWithdrawalService.standing(purchase)
    if statement is not None:
        GiftCardWithdrawalService.ask_again(statement)
    else:
        GiftCardService.send_reversal_alert(
            purchase, GiftCardReversalReason.DISPUTE_WON, awaited
        )


def _tell_staff_were_wrong(
    purchase: GiftCardPurchase, dispute: GiftCardDispute
) -> None:
    """The provider reports a win of a dispute staff recorded as lost. The
    card stays voided, because a loss is final, so staff settle it with the
    buyer. Told once."""
    if (
        dispute.closed_by_id is None
        or dispute.provider_said == DisputeReading.WON
    ):
        return
    dispute.provider_said = DisputeReading.WON
    dispute.save(update_fields=["provider_said", "updated_at"])
    logger.error(
        "Gift card purchase %s: the provider won a dispute that staff "
        "recorded as lost",
        purchase.uuid,
    )
    GiftCardService.send_reversal_alert(
        purchase, GiftCardReversalReason.WON_AFTER_LOSS, Decimal(0)
    )
