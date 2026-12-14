"""The EU withdrawal function: who may withdraw from an order, until when,
from which lines, and what staff do with the statement.

The law: art. 9 and 11a of Directive 2011/83/EU (art. 3ζα ν. 2251/1994).
The consumer has 14 days from receiving the goods, or longer where the
store's return window (``RETURN_WINDOW_DAYS``) says so; before delivery
they may always withdraw. The last day counts whole, in the store's
timezone.

:class:`WithdrawalService` is the one place these rules live: the API views
and the admin only call it. Nothing here moves money or stock; an accepted
statement is refunded by staff (``order.refunds.service``) once the goods
are back.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core import store_settings
from core.utils.email import is_same_mailbox
from order.checkout.discounts import discounted_line_gross
from order.enum.status import OrderStatus, PaymentStatus
from order.enum.withdrawal import OrderWithdrawalStatus
from order.models import (
    Order,
    OrderHistory,
    OrderItem,
    OrderWithdrawal,
    OrderWithdrawalItem,
)
from order.refunds.refund_lines import covered_units, held_values
from order.tasks.withdrawal import (
    send_withdrawal_alert_email,
    send_withdrawal_received_email,
)
from shipping.delivery import next_business_day
from tenant import celery as tenant_celery
from tenant.membership import is_store_staff

logger = logging.getLogger(__name__)

#: The period art. 9 of Directive 2011/83/EU gives, which a store can
#: lengthen with ``RETURN_WINDOW_DAYS`` and never shorten.
LEGAL_WITHDRAWAL_DAYS = 14

#: Order statuses with nothing left to withdraw from: never sent, refunded,
#: or RETURNED, whose goods are back with the store (a parcel refused at
#: the door is one, and was never delivered, so no period would end it).
_CLOSED_STATUSES = frozenset(
    {
        OrderStatus.CANCELED,
        OrderStatus.RETURNED,
        OrderStatus.REFUNDED,
    }
)

#: What staff may move a statement to, from each status.
_STATUS_MOVES: dict[str, frozenset[str]] = {
    OrderWithdrawalStatus.SUBMITTED: frozenset(
        {OrderWithdrawalStatus.ACCEPTED, OrderWithdrawalStatus.REJECTED}
    ),
    OrderWithdrawalStatus.ACCEPTED: frozenset(
        {OrderWithdrawalStatus.REFUNDED, OrderWithdrawalStatus.REJECTED}
    ),
    OrderWithdrawalStatus.REJECTED: frozenset(),
    OrderWithdrawalStatus.REFUNDED: frozenset(),
}


class WithdrawalNotAvailable(Exception):
    """There is nothing this caller can withdraw from. One error for a
    wrong email, an unknown number and an order past its period, so the
    public form cannot be used to find orders."""


class WithdrawalLinesError(Exception):
    """The lines asked for cannot be withdrawn from as asked."""

    def __init__(self, message: StrOrPromise, *, code: str) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class WithdrawalStatusError(Exception):
    """A statement cannot move to the status asked for from its own."""


@dataclass(frozen=True, slots=True)
class WithdrawableLine:
    item: OrderItem
    #: Units still open to a withdrawal.
    quantity: int
    #: Units already refunded or restocked (``OrderWithdrawalItem
    #: .refunded_before``).
    refunded: int


@dataclass(frozen=True, slots=True)
class Eligibility:
    """What an order can still be withdrawn from."""

    #: The last day a statement can be sent; ``None`` while the order was
    #: not delivered yet, when no period runs.
    deadline: date | None
    lines: tuple[WithdrawableLine, ...]


class WithdrawalService:
    @staticmethod
    def period_days() -> int:
        return max(
            LEGAL_WITHDRAWAL_DAYS,
            int(store_settings.store_setting("RETURN_WINDOW_DAYS")),
        )

    @classmethod
    def deadline(cls, order: Order) -> date | None:
        """The last day of the period, counted from the first time the
        order was delivered; ``None`` before that.

        A period whose last day is a Saturday, a Sunday or a public holiday
        ends with the next working day (Regulation 1182/71 art. 3(4), which
        recital 41 of Directive 2011/83/EU applies to the withdrawal
        period): ``next_business_day``, on the Greek public-holiday
        calendar the platform's delivery dates use."""
        delivered_at = (
            OrderHistory.objects.deliveries()
            .filter(order=order)
            .order_by("created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        if delivered_at is None:
            return None
        return next_business_day(
            timezone.localdate(delivered_at) + timedelta(days=cls.period_days())
        )

    @classmethod
    def eligibility(
        cls, order: Order, *, at: datetime | None = None
    ) -> Eligibility | None:
        """What can be withdrawn from *order* at *at* (now by default), or
        ``None``: the order is canceled, fully refunded or erased, its
        period is over, or no line has a unit left."""
        if (
            order.status in _CLOSED_STATUSES
            or order.payment_status == PaymentStatus.REFUNDED
            or order.personal_data_erased_at is not None
        ):
            return None
        deadline = cls.deadline(order)
        if deadline is not None and timezone.localdate(at) > deadline:
            return None
        lines = tuple(line for line in cls._lines(order) if line.quantity > 0)
        if not lines:
            return None
        return Eligibility(deadline=deadline, lines=lines)

    @staticmethod
    def _lines(order: Order) -> list[WithdrawableLine]:
        """Every line of *order* with the units still open.

        A unit is used up by a refund (restocked on its line, or paid back
        by a refund of that line) or by a statement staff did not reject.
        The two describe the same unit once a statement is refunded, so
        they are not added up: the refunds recorded when a standing
        statement was sent came before it, and its units and those of every
        standing statement sent after it come on top of those. Refunds
        recorded since are those statements' own, unless they exceed them.
        A statement's count of earlier refunds is capped by the line's
        refunds now: one of them declined since gives its unit back.
        """
        items = list(OrderItem.objects.filter(order=order).order_by("pk"))
        held = held_values(order).goods
        gross: dict[int, Decimal] = (
            discounted_line_gross(order, items) if held else {}
        )

        # Each line's standing statements, newest first: (units of this
        # statement and every later one, refunds recorded before it).
        claims: defaultdict[int, list[tuple[int, int]]] = defaultdict(list)
        for item_pk, quantity, refunded_before in (
            OrderWithdrawalItem.objects.filter(withdrawal__order=order)
            .exclude(withdrawal__status=OrderWithdrawalStatus.REJECTED)
            .order_by("-withdrawal__submitted_at", "-withdrawal_id")
            .values_list("order_item_id", "quantity", "refunded_before")
        ):
            later = claims[item_pk][-1][0] if claims[item_pk] else 0
            claims[item_pk].append((later + quantity, refunded_before))

        lines = []
        for item in items:
            refunded = item.refunded_quantity
            if item.pk in held:
                refunded = max(
                    refunded,
                    covered_units(gross[item.pk], item.quantity, held[item.pk]),
                )
            used = max(
                [
                    refunded,
                    *(
                        min(refunded_before, refunded) + units
                        for units, refunded_before in claims[item.pk]
                    ),
                ]
            )
            lines.append(
                WithdrawableLine(
                    item=item,
                    quantity=max(item.quantity - used, 0),
                    refunded=refunded,
                )
            )
        return lines

    @staticmethod
    def find_by_email(order_id: int, email: str) -> Order | None:
        """The order the public form names: its number and the email it was
        placed with, for an order served as a guest's only. An account
        holder's order is withdrawn signed in (``find_owned``), so knowing
        someone's email never opens their account's orders (owner,
        2026-12-14). The period, not the guest access window, bounds it."""
        order = Order.objects.filter(pk=order_id).first()
        if (
            order is None
            or not order.served_as_guest
            or not is_same_mailbox(email, order.email)
        ):
            return None
        return order

    @staticmethod
    def find_owned(order_id: int, user) -> Order | None:
        """The signed-in owner's order, by the order API's own rule: an
        order served as a guest's is not opened by signing in. Staff are
        never "the owner": their identity comes from another table, so its
        id means nothing here."""
        order = Order.objects.filter(pk=order_id).first()
        if (
            order is None
            or is_store_staff(user)
            or order.served_as_guest
            or order.user_id != user.id
        ):
            return None
        return order

    @classmethod
    @transaction.atomic
    def submit(
        cls,
        order: Order,
        *,
        key: UUID,
        full_name: str,
        lines: Sequence[tuple[int, int]],
        reason: str = "",
        user=None,
    ) -> OrderWithdrawal:
        """Record the statement for *lines* (``(order item id, units)``),
        note it on the order and queue the acknowledgement to the order's
        email and the alert to the store.

        *key* is the one-time key the sender made for this statement: sent
        again (a retry, a second tap), it returns the statement it first
        recorded and writes and sends nothing, so a partial withdrawal is
        never recorded twice. A key already used for another order is
        refused like an order that cannot be withdrawn, also when the
        other order records it first while this one waits (the two hold
        different order locks, so the key's unique constraint decides).

        Raises :class:`WithdrawalNotAvailable` or
        :class:`WithdrawalLinesError`, having written nothing.
        """
        # When the customer confirmed: the period is judged by it, not by
        # when the lock below is granted.
        confirmed_at = timezone.now()
        # The lock the refunds and restocks take too: two statements, or a
        # statement and a refund, cannot both claim the same unit.
        locked = Order.objects.select_for_update().filter(pk=order.pk).first()
        if locked is None:
            raise WithdrawalNotAvailable
        # Under the order's lock, so two sends of one key are serialised.
        recorded = OrderWithdrawal.objects.filter(uuid=key).first()
        if recorded is not None:
            if recorded.order_id != locked.pk:
                raise WithdrawalNotAvailable
            return recorded
        eligibility = cls.eligibility(locked, at=confirmed_at)
        if eligibility is None:
            raise WithdrawalNotAvailable
        available = {line.item.pk: line for line in eligibility.lines}
        cls._check_lines(lines, available)

        try:
            with transaction.atomic():
                withdrawal = OrderWithdrawal.objects.create(
                    uuid=key,
                    order=locked,
                    full_name=full_name,
                    email=locked.email,
                    reason=reason,
                    submitted_at=confirmed_at,
                )
        except IntegrityError:
            if OrderWithdrawal.objects.filter(uuid=key).exists():
                raise WithdrawalNotAvailable from None
            raise
        OrderWithdrawalItem.objects.bulk_create(
            OrderWithdrawalItem(
                withdrawal=withdrawal,
                order_item=available[item_pk].item,
                quantity=quantity,
                refunded_before=available[item_pk].refunded,
            )
            for item_pk, quantity in lines
        )
        OrderHistory.log_note(
            order=locked,
            note=(
                f"Withdrawal statement {withdrawal.pk} received: "
                f"{sum(quantity for _pk, quantity in lines)} unit(s)"
            ),
            user=user,
            withdrawal_id=withdrawal.pk,
        )
        tenant_celery.dispatch_on_commit(
            send_withdrawal_received_email, [withdrawal.pk]
        )
        tenant_celery.dispatch_on_commit(
            send_withdrawal_alert_email, [withdrawal.pk]
        )
        logger.info(
            "Withdrawal %s submitted for order %s", withdrawal.pk, locked.pk
        )
        return withdrawal

    @staticmethod
    def _check_lines(
        lines: Sequence[tuple[int, int]],
        available: dict[int, WithdrawableLine],
    ) -> None:
        if not lines:
            raise WithdrawalLinesError(
                _("Choose at least one item."),
                code="withdrawal_lines_required",
            )
        if len({item_pk for item_pk, _quantity in lines}) != len(lines):
            raise WithdrawalLinesError(
                _("Name each item only once."),
                code="withdrawal_line_duplicate",
            )
        for item_pk, quantity in lines:
            if item_pk not in available:
                raise WithdrawalLinesError(
                    _(
                        "An item chosen is not on this order or has nothing "
                        "left to withdraw from."
                    ),
                    code="withdrawal_line_unavailable",
                )
            if quantity < 1:
                raise WithdrawalLinesError(
                    _("Quantity must be greater than 0."),
                    code="quantity_not_positive",
                )
            if quantity > available[item_pk].quantity:
                raise WithdrawalLinesError(
                    _(
                        "You cannot withdraw from more units than are left "
                        "on this item."
                    ),
                    code="withdrawal_quantity_exceeded",
                )

    @classmethod
    def accept(cls, withdrawal: OrderWithdrawal) -> None:
        cls._move(withdrawal, OrderWithdrawalStatus.ACCEPTED)

    @classmethod
    def reject(cls, withdrawal: OrderWithdrawal, note: str) -> None:
        cls._move(withdrawal, OrderWithdrawalStatus.REJECTED, note=note)

    @classmethod
    def mark_refunded(cls, withdrawal: OrderWithdrawal) -> None:
        """Record that the customer has been paid back. Moves no money:
        that is the order's Refund action."""
        cls._move(withdrawal, OrderWithdrawalStatus.REFUNDED)

    @staticmethod
    @transaction.atomic
    def _move(
        withdrawal: OrderWithdrawal, status: str, *, note: str | None = None
    ) -> None:
        # The order first, as a submit and an erasure do: rejecting gives
        # units back.
        order = (
            Order.objects.all_with_deleted()
            .select_for_update()
            .filter(pk=withdrawal.order_id)
            .first()
        )
        # Checked under the lock an erasure holds: a note written after it
        # could name the buyer again, and nothing would ever erase it.
        if (
            note is not None
            and order is not None
            and order.personal_data_erased_at is not None
        ):
            raise WithdrawalStatusError(
                _(
                    "The buyer's personal data on this order was erased, so "
                    "its statements can no longer take a note."
                )
            )
        locked = OrderWithdrawal.objects.select_for_update().get(
            pk=withdrawal.pk
        )
        if status not in _STATUS_MOVES[locked.status]:
            raise WithdrawalStatusError(
                _("A withdrawal that is %(from)s cannot become %(to)s.")
                % {
                    "from": OrderWithdrawalStatus(locked.status).label,
                    "to": OrderWithdrawalStatus(status).label,
                }
            )
        locked.status = status
        update_fields = ["status", "updated_at"]
        if note is not None:
            locked.staff_note = note
            update_fields.append("staff_note")
        locked.save(update_fields=update_fields)
        OrderHistory.log_note(
            order=locked.order,
            note=f"Withdrawal statement {locked.pk} {status}",
            withdrawal_id=locked.pk,
        )
        withdrawal.status = locked.status
        withdrawal.staff_note = locked.staff_note
