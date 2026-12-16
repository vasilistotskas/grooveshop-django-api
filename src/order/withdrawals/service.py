"""The EU withdrawal function: who may withdraw from an order, until when,
from which lines, and what staff do with the statement.

The law: art. 9 and 11a of Directive 2011/83/EU (art. 3ζα ν. 2251/1994).
The consumer has 14 days from receiving the goods, or longer where the
store's return window (``RETURN_WINDOW_DAYS``) said so when the order was
placed; before delivery they may always withdraw. The last day counts
whole, in the platform's time zone (``TIME_ZONE``).

:class:`WithdrawalService` is the one place these rules live: the API views
and the admin only call it. Nothing here moves money or stock; an accepted
statement is refunded by staff (``order.refunds.service``) once the goods
are back.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from django import db as django_db
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from django_tenants import utils as tenant_utils

from core.utils.email import is_same_mailbox
from order.checkout.discounts import (
    DiscountSnapshotMismatch,
    discounted_line_gross,
)
from order.enum.status import OrderStatus, PaymentStatus
from order.enum.withdrawal import (
    OrderWithdrawalRefundedBy,
    OrderWithdrawalStatus,
)
from order.models import (
    Order,
    OrderHistory,
    OrderItem,
    OrderWithdrawal,
    OrderWithdrawalItem,
)
from order.models.refund_attempt import RefundAttempt, RefundAttemptStatus
from order.refunds.refund_lines import (
    NO_UNITS,
    paid_units,
    statement_refund_room,
)
from order.tasks.withdrawal import (
    send_withdrawal_alert_email,
    send_withdrawal_received_email,
)
from shipping.delivery import next_business_day
from tenant import celery as tenant_celery
from tenant.membership import is_store_staff

logger = logging.getLogger(__name__)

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


@dataclass(frozen=True, slots=True)
class Eligibility:
    """What an order can still be withdrawn from."""

    #: The last day a statement can be sent; ``None`` while the order was
    #: not delivered yet, when no period runs.
    deadline: date | None
    lines: tuple[WithdrawableLine, ...]


class WithdrawalService:
    @classmethod
    def deadline(cls, order: Order) -> date | None:
        """The last day of the period, counted from the first time the
        order was delivered; ``None`` before that.

        The period is the order's own (``Order.withdrawal_period_days``),
        fixed when it was placed: the store's return window of today
        decides new orders only.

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
            timezone.localdate(delivered_at)
            + timedelta(days=order.withdrawal_period_days)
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

        A unit is used up by a statement staff did not reject, or by a
        refund or restock made for none. For a line of ``n`` units:

        * ``S`` is the units of its standing statements together. What was
          refunded or restocked for one of them (``RefundAttempt.withdrawal``,
          ``OrderWithdrawalItem.restocked``) is that statement's own units,
          already inside ``S``; standing statements never overlap
          (``submit`` checks the open units).
        * The rest are units no statement owns: the restocked units of the
          line (``OrderItem.refunded_quantity``) beyond those recorded on a
          statement, and the units refunds made for no standing statement
          paid for (``refund_lines.paid_units``; a declined refund gives
          its unit back). A refund and a restock made for no statement can
          describe the same units (the goods came back and the money went,
          "Return and refund"), so the most of the two counts, never their
          sum.

        ``used = min(n, S + max(restocked elsewhere, paid elsewhere))``, and
        ``n`` for a line paid back in full, whoever the refunds were for.
        """
        items = list(OrderItem.objects.filter(order=order).order_by("pk"))
        paid = paid_units(order)

        standing: defaultdict[int, list[tuple[int, int, int]]] = defaultdict(
            list
        )
        for item_pk, withdrawal_pk, quantity, restocked in (
            OrderWithdrawalItem.objects.filter(withdrawal__order=order)
            .exclude(withdrawal__status=OrderWithdrawalStatus.REJECTED)
            .values_list(
                "order_item_id", "withdrawal_id", "quantity", "restocked"
            )
        ):
            standing[item_pk].append((withdrawal_pk, quantity, restocked))

        lines = []
        for item in items:
            units = paid.get(item.pk, NO_UNITS)
            statements = standing[item.pk]
            claimed = sum(quantity for _pk, quantity, _restocked in statements)
            restocked_elsewhere = item.refunded_quantity - sum(
                restocked for _pk, _quantity, restocked in statements
            )
            owners = {withdrawal_pk for withdrawal_pk, _q, _r in statements}
            paid_elsewhere = sum(
                count
                for withdrawal_pk, count in units.by_statement.items()
                if withdrawal_pk not in owners
            )
            used = min(
                item.quantity,
                claimed + max(restocked_elsewhere, paid_elsewhere),
            )
            if units.total == item.quantity:
                used = item.quantity
            lines.append(
                WithdrawableLine(item=item, quantity=item.quantity - used)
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
    @transaction.atomic
    def accept(cls, withdrawal: OrderWithdrawal) -> bool:
        """Accept the statement. If settled refunds have already paid back
        every line on it in full, close it as REFUNDED in the same
        transaction (:meth:`settle_if_refunded`). One with units left to
        refund stays ACCEPTED even when they are worth nothing (a free
        gift): "Refund this statement" is where staff record them as back.
        An order whose lines cannot be valued (``DiscountSnapshotMismatch``)
        leaves it ACCEPTED: staff can still accept it and mark it refunded.
        Returns whether the statement closed as REFUNDED."""
        cls._move(withdrawal, OrderWithdrawalStatus.ACCEPTED)
        try:
            room = statement_refund_room(withdrawal.order, withdrawal)
            return not any(room.values()) and cls.settle_if_refunded(withdrawal)
        except DiscountSnapshotMismatch as error:
            logger.warning(
                "Withdrawal %s accepted without comparing it with the "
                "order's refunds: %s",
                withdrawal.pk,
                error,
            )
            return False

    @classmethod
    def reject(cls, withdrawal: OrderWithdrawal, note: str) -> None:
        """Reject the statement, giving its units back. Refused once a
        refund (pending or settled) was made for it or a restock was
        recorded on it: those units were handed back, and rejecting would
        leave the refund paying a statement that no longer stands."""
        cls._move(withdrawal, OrderWithdrawalStatus.REJECTED, note=note)

    @classmethod
    def mark_refunded(cls, withdrawal: OrderWithdrawal) -> None:
        """Staff record that the customer has been paid back. Moves no
        money. For money that went back outside a refund made for the
        statement (a refund in the payment provider's dashboard, which no
        code can tie to a statement): a refund made for it marks it by
        itself once it settles (:meth:`settle_if_refunded`). Recorded as
        staff's word, so a failed refund never reopens it."""
        cls._move(
            withdrawal,
            OrderWithdrawalStatus.REFUNDED,
            refunded_by=OrderWithdrawalRefundedBy.STAFF,
        )

    @classmethod
    @transaction.atomic
    def settle_if_refunded(cls, withdrawal: OrderWithdrawal) -> bool:
        """Move an ACCEPTED statement to REFUNDED when the settled refunds
        made for it have paid for every unit of it (:meth:`_covered`), in
        money no refund still PENDING can take back. Returns whether it moved;
        a statement in another status is left as it is."""
        _order, locked = cls._lock(withdrawal)
        if locked.status != OrderWithdrawalStatus.ACCEPTED or not cls._covered(
            locked, settled=True
        ):
            return False
        cls._write(
            locked,
            OrderWithdrawalStatus.REFUNDED,
            refunded_by=OrderWithdrawalRefundedBy.REFUNDS,
        )
        withdrawal.status = locked.status
        withdrawal.refunded_by = locked.refunded_by
        return True

    @classmethod
    def recheck_after_commit(cls, order_id: int) -> None:
        """:meth:`recheck_statements` once the caller's transaction has
        committed, in one of its own: what the refund's booking writes is
        then in place, and a failure here never undoes the booking (staff
        can still mark a statement). It runs in the store's schema: a webhook
        commits after it has left its ``schema_context``."""
        schema_name = django_db.connection.schema_name

        def recheck() -> None:
            with tenant_utils.schema_context(schema_name):
                cls.recheck_statements(order_id)

        transaction.on_commit(recheck, robust=True)

    @classmethod
    def recheck_statements(cls, order_id: int) -> None:
        """Compare every statement of the order that its refunds decide with
        what they paid for, after one of them was answered or reported
        failed: one no longer paid is reopened, one now paid is closed. One
        staff marked refunded is left alone: staff confirmed that money went
        back elsewhere."""
        statements = OrderWithdrawal.objects.filter(order_id=order_id)
        for statement in statements.filter(
            status=OrderWithdrawalStatus.REFUNDED,
            refunded_by=OrderWithdrawalRefundedBy.REFUNDS,
        ).order_by("pk"):
            cls.reopen_if_unpaid(statement)
        for statement in statements.filter(
            status=OrderWithdrawalStatus.ACCEPTED
        ).order_by("pk"):
            cls.settle_if_refunded(statement)

    @classmethod
    @transaction.atomic
    def reopen_if_unpaid(cls, withdrawal: OrderWithdrawal) -> bool:
        """Move a REFUNDED statement back to ACCEPTED when a refund that paid
        for it (made for it, or for no statement on a line it refunded in
        full) was reported failed after it settled and the settled refunds
        no longer pay for all of it, so staff can make the refund again for
        it. Only a statement settled refunds made REFUNDED moves; one staff
        marked stays. Returns whether it moved."""
        _order, locked = cls._lock(withdrawal)
        if (
            locked.status != OrderWithdrawalStatus.REFUNDED
            or locked.refunded_by != OrderWithdrawalRefundedBy.REFUNDS
            or cls._covered(locked, settled=False)
        ):
            return False
        cls._write(locked, OrderWithdrawalStatus.ACCEPTED, refunded_by="")
        withdrawal.status = locked.status
        withdrawal.refunded_by = locked.refunded_by
        return True

    @classmethod
    @transaction.atomic
    def record_restock(
        cls,
        order: Order,
        withdrawal_id: int,
        quantities: Mapping[int, int],
    ) -> None:
        """Count *quantities* (order line pk to units put back on the
        shelf) as restocked for the statement *withdrawal_id*. The caller
        holds the order's lock and has restocked the units
        (``OrderItem.refund``).

        Raises :class:`~django.core.exceptions.ValidationError`, having
        written nothing, for a statement that is not this order's or was
        rejected, a line that is not on it, and more units than the line
        has left to restock."""
        statement = (
            OrderWithdrawal.objects.select_for_update()
            .filter(pk=withdrawal_id, order=order)
            .first()
        )
        if statement is None:
            raise ValidationError(
                _("The withdrawal statement is not on this order."),
                code="withdrawal_not_on_order",
            )
        if statement.status == OrderWithdrawalStatus.REJECTED:
            raise ValidationError(
                _("A rejected statement takes no restock."),
                code="withdrawal_rejected",
            )
        lines = {
            line.order_item_id: line
            for line in OrderWithdrawalItem.objects.select_for_update(
                of=("self",)
            ).filter(withdrawal=statement)
        }
        for item_pk, units in quantities.items():
            line = lines.get(item_pk)
            if line is None:
                raise ValidationError(
                    _("A line chosen is not on the withdrawal statement."),
                    code="withdrawal_line_not_on_statement",
                )
            if units < 1 or line.restocked + units > line.quantity:
                raise ValidationError(
                    _(
                        "The statement has only %(left)s unit(s) of this "
                        "line left to restock."
                    )
                    % {"left": line.quantity - line.restocked},
                    code="withdrawal_restock_exceeded",
                )
        for item_pk, units in quantities.items():
            OrderWithdrawalItem.objects.filter(pk=lines[item_pk].pk).update(
                restocked=models.F("restocked") + units
            )

    @staticmethod
    def _lock(
        withdrawal: OrderWithdrawal,
    ) -> tuple[Order | None, OrderWithdrawal]:
        """Lock the order, then the statement (the order every writer
        takes: a submit and an erasure lock the order first)."""
        order = (
            Order.objects.all_with_deleted()
            .select_for_update()
            .filter(pk=withdrawal.order_id)
            .first()
        )
        locked = OrderWithdrawal.objects.select_for_update().get(
            pk=withdrawal.pk
        )
        return order, locked

    @staticmethod
    def _covered(statement: OrderWithdrawal, *, settled: bool) -> bool:
        """Whether refunds made for *statement* have paid for every unit of
        it, or settled refunds have paid back the whole line, whoever they
        were made for. With *settled*, only units that no refund still PENDING
        can change count (``PaidUnits.settled``). Restocks do not count:
        refunded means the money went back. A line worth nothing (a free
        gift) refunds no money and is left out."""
        # Valued against the whole order: the line snapshots add up to the
        # order's discount only all together.
        gross = discounted_line_gross(statement.order)
        paid = paid_units(statement.order)
        for line in statement.items.all():
            if gross[line.order_item_id] <= 0:
                continue
            units = paid.get(line.order_item_id, NO_UNITS)
            counted = units.settled if settled else units.by_statement
            if (
                not units.in_full
                and counted.get(statement.pk, 0) < line.quantity
            ):
                return False
        return True

    @staticmethod
    def _write(
        statement: OrderWithdrawal,
        status: str,
        *,
        note: str | None = None,
        refunded_by: str | None = None,
    ) -> None:
        statement.status = status
        update_fields = ["status", "updated_at"]
        if refunded_by is not None:
            statement.refunded_by = refunded_by
            update_fields.append("refunded_by")
        if note is not None:
            statement.staff_note = note
            update_fields.append("staff_note")
        statement.save(update_fields=update_fields)
        OrderHistory.log_note(
            order=statement.order,
            note=f"Withdrawal statement {statement.pk} {status}",
            withdrawal_id=statement.pk,
        )

    @classmethod
    @transaction.atomic
    def _move(
        cls,
        withdrawal: OrderWithdrawal,
        status: str,
        *,
        note: str | None = None,
        refunded_by: str | None = None,
    ) -> None:
        # The order first, as a submit and an erasure do: rejecting gives
        # units back.
        order, locked = cls._lock(withdrawal)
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
        if status not in _STATUS_MOVES[locked.status]:
            raise WithdrawalStatusError(
                _("A withdrawal that is %(from)s cannot become %(to)s.")
                % {
                    "from": OrderWithdrawalStatus(locked.status).label,
                    "to": OrderWithdrawalStatus(status).label,
                }
            )
        if status == OrderWithdrawalStatus.REJECTED and cls._has_refund(locked):
            raise WithdrawalStatusError(
                _(
                    "A refund or a restock was already made for this "
                    "statement, so it cannot be rejected."
                )
            )
        cls._write(locked, status, note=note, refunded_by=refunded_by)
        withdrawal.status = locked.status
        withdrawal.staff_note = locked.staff_note
        withdrawal.refunded_by = locked.refunded_by

    @staticmethod
    def _has_refund(statement: OrderWithdrawal) -> bool:
        """Whether a refund that holds its money (pending or settled) was
        made for *statement*, or a restock was recorded on it."""
        return (
            RefundAttempt.objects.filter(withdrawal=statement)
            .exclude(status=RefundAttemptStatus.DECLINED)
            .exists()
            or statement.items.filter(restocked__gt=0).exists()
        )
