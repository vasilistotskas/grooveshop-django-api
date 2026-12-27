"""An order's personal data: what a data export lists and GDPR erasure
clears (``user.services.gdpr``).

One definition, on the model: ``Order.PERSONAL_FIELDS`` and
``Order.PERSONAL_METADATA``, plus the order's withdrawal statements and each
carrier's own records of the order
(``ShippingCarrierInterface.erase_recipient_data`` / ``recipient_data``).
Soft-deleted orders are the subject's too, so every query here reads
``all_with_deleted``.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone

from core.utils.json_paths import drop_paths, pick_paths
from core.utils.redaction import redact, redaction_texts
from order.communications.email_claim import NOTE_OF_EMAIL
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.payment_attempt import NOTE_OF_ATTEMPT
from order.enum.status import OrderStatus
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.models.stock_log import StockLog
from order.models.withdrawal import OrderWithdrawal
from shipping.interfaces import registered_providers

logger = logging.getLogger(__name__)

PLACEHOLDER_NAME = "[deleted]"

#: The address in the text of a note that an email went out, from before such
#: a note named it apart (``NOTE_OF_EMAIL``).
_EMAILED_TO = re.compile(r"(?:email sent|emailed) to (\S+@\S+)")


def keeps_billing() -> Q:
    """Orders whose billing fields (``Order.BILLING_FIELDS``) erasure keeps:
    an invoice was issued in AADE's timologio app (its MARK or number is
    recorded), or one is owed: an INVOICE order that was not canceled,
    which staff issue by hand from those fields. Any other order has no
    document that needs them (a retail receipt keeps its own
    ``buyer_snapshot``)."""

    return (
        Q(timologio_invoice_mark__isnull=False)
        | ~Q(timologio_invoice_number="")
        | (
            Q(document_type=OrderDocumentTypeEnum.INVOICE)
            & ~Q(status=OrderStatus.CANCELED)
        )
    )


def export_order(order: Any) -> dict[str, Any]:
    """The personal part of *order* in a data export: every field in
    ``PERSONAL_FIELDS``, the ``PERSONAL_METADATA`` it holds and the
    withdrawal statements sent for it."""

    return {
        **{field: getattr(order, field) for field in Order.PERSONAL_FIELDS},
        "phone": str(order.phone) if order.phone else None,
        "metadata": pick_paths(order.metadata, Order.PERSONAL_METADATA),
        "withdrawals": [
            {
                "full_name": withdrawal.full_name,
                "email": withdrawal.email,
                "reason": withdrawal.reason,
                "status": withdrawal.status,
                "submitted_at": withdrawal.submitted_at.isoformat(),
                "lines": [
                    {
                        "item_id": line.order_item_id,
                        "quantity": line.quantity,
                    }
                    for line in withdrawal.items.all()
                ],
            }
            for withdrawal in order.withdrawals.all()
        ],
    }


def carrier_data(order_ids: list[int]) -> dict[int, dict]:
    """What the carriers reported about each order's recipient, for a data
    export, by order id."""
    data: dict[int, dict] = {}
    for carrier in registered_providers():
        for order_id, entry in carrier.recipient_data(order_ids).items():
            data.setdefault(order_id, {}).update(entry)
    return data


def erase_orders(
    order_ids: list[int], *, placeholder_email: str
) -> dict[str, int]:
    """Clear the buyer's personal data from the given orders and every
    copy of it, and stamp them ``personal_data_erased_at``. The email is
    replaced with *placeholder_email*, the one the rest of the subject's
    records get.

    The buyer's values (email, name, phone, the typed cancel reason) are
    read first, while the order holds them: the copies in free text are
    found by them. Runs in the caller's transaction, which holds the
    orders' locks to its end.
    """

    if not order_ids:
        return {"orders_anonymised": 0, "carrier_pii_scrubbed": 0}
    # The orders' locks first, the ones a withdrawal's send and staff's
    # decision on it take: neither can write the buyer's values between
    # the read below and the erase.
    list(
        Order.objects.all_with_deleted()
        .select_for_update()
        .filter(id__in=order_ids)
        .order_by("id")
        .values_list("id", flat=True)
    )
    values = _buyer_values(order_ids)
    counts = erase_carrier_data(order_ids, buyer_values=values)
    counts["copies_redacted"] = _erase_copies(values)

    placeholders = {
        "first_name": PLACEHOLDER_NAME,
        "last_name": PLACEHOLDER_NAME,
        "email": placeholder_email,
        "street": PLACEHOLDER_NAME,
        "city": PLACEHOLDER_NAME,
    }
    erased = {
        field: placeholders.get(field, "")
        for field in Order.PERSONAL_FIELDS
        if field not in Order.BILLING_FIELDS
    }
    orders = Order.objects.all_with_deleted().filter(id__in=order_ids)
    counts["orders_anonymised"] = orders.update(user=None, **erased)
    counts["withdrawals_anonymised"] = OrderWithdrawal.objects.filter(
        order_id__in=order_ids
    ).update(full_name=PLACEHOLDER_NAME, email=placeholder_email, reason="")
    _clear_and_stamp(order_ids)
    return counts


def _clear_and_stamp(order_ids: list[int]) -> None:
    """What every erased order ends with: the billing fields cleared unless
    an invoice needs them (:func:`keeps_billing`), ``PERSONAL_METADATA``
    dropped, and the ``personal_data_erased_at`` stamp the daily sweep
    reads."""

    orders = Order.objects.all_with_deleted().filter(id__in=order_ids)
    orders.exclude(keeps_billing()).update(
        **dict.fromkeys(Order.BILLING_FIELDS, "")
    )
    for order_id, metadata in orders.values_list("id", "metadata"):
        if drop_paths(metadata, Order.PERSONAL_METADATA):
            Order.objects.all_with_deleted().filter(id=order_id).update(
                metadata=metadata
            )
    orders.update(personal_data_erased_at=timezone.now())


def erase_carrier_data(
    order_ids: list[int], *, buyer_values: dict[int, list[str]]
) -> dict[str, int]:
    """Every carrier's records of the given orders, cleared of the
    recipient; *buyer_values* are what to redact from the free text staff
    wrote on them, by order. Also what clears the carrier data that
    reaches an order after its erasure (``erase_late_carrier_data``), when
    those values are gone."""
    counts = {"carrier_pii_scrubbed": 0}
    if not order_ids:
        return counts
    for carrier in registered_providers():
        for kind, rows in carrier.erase_recipient_data(
            order_ids, buyer_values=buyer_values
        ).items():
            counts[kind] = counts.get(kind, 0) + rows
    return counts


# Orders finished per transaction by :func:`finish_earlier_erasures`: small,
# as the carriers' erase of a batch searches their call history for every
# voucher of it.
_FINISH_BATCH = 50


def erase_late_carrier_data() -> dict[str, int]:
    """The daily sweep of erased orders: clear the carrier data that
    arrived after an erasure, clear the billing fields of an order that
    stopped needing them (:func:`keeps_billing`: an owed invoice whose
    order was canceled since), and last, finish the orders an earlier
    erasure left (:func:`finish_earlier_erasures`).

    A parcel still moving when its buyer is erased goes on being tracked,
    delivered and paid out: each poll, webhook and COD answer writes the
    recipient's details again, the last one (who took delivery, the COD
    receiver) included. An erased order is swept again when a carrier wrote
    a record of it (``orders_written_since``) within the last
    ``ERASURE_CARRIER_SWEEP_LOOKBACK_DAYS``: longer than any gap between two
    daily runs, so no write is missed. The carriers start from the rows
    written since then, so the sweep's cost follows what they wrote, not
    how many orders were ever erased.
    """

    since = timezone.now() - timedelta(
        days=settings.ERASURE_CARRIER_SWEEP_LOOKBACK_DAYS
    )
    written: set[int] = set()
    for carrier in registered_providers():
        written |= carrier.orders_written_since(since)
    swept = sorted(
        Order.objects.all_with_deleted()
        .filter(id__in=written, personal_data_erased_at__isnull=False)
        .values_list("id", flat=True)
    )
    counts = erase_carrier_data(swept, buyer_values={})
    counts["billing_cleared"] = (
        Order.objects.all_with_deleted()
        .filter(personal_data_erased_at__isnull=False)
        .exclude(keeps_billing())
        .exclude(**dict.fromkeys(Order.BILLING_FIELDS, ""))
        .update(**dict.fromkeys(Order.BILLING_FIELDS, ""))
    )
    # Last: a batch of it that fails cannot keep the sweep above from
    # running.
    finished, failed = finish_earlier_erasures()
    counts["earlier_erasures_finished"] = finished
    counts["earlier_erasures_failed"] = failed
    return counts


def finish_earlier_erasures() -> tuple[int, int]:
    """Finish the orders an erasure from before this module left: it
    blanked the order's columns, with the placeholder email
    (``deleted-<hex>@deleted.invalid``), and kept every copy (the browser
    identity and cancel reason in ``metadata``, the reason's copies, the
    "email sent to <address>" history notes, the carriers' records).

    In batches, each one transaction: the carriers' records are cleared,
    the copies redacted by what is left on the order (the cancel reason)
    and the history by every email address it names, as the buyer's is
    gone; the stamp comes last (:func:`_clear_and_stamp`), so a stamped
    order is always one whose carrier records were cleared. A batch that
    fails is rolled back, logged and left for the next day, and the next
    batch runs: the batches page by id, so one that keeps failing cannot
    hold the others back. Returns the orders finished and those whose
    batch failed. Idempotent: a stamped order is never matched again. Found through the email's trigram index
    (``order_email_search_ix``). A soft-deleted order that erasure skipped
    was unlinked from its account with its data and cannot be told apart
    from a guest's."""

    pending = (
        Order.objects.all_with_deleted()
        .filter(
            user__isnull=True,
            email__startswith="deleted-",
            email__endswith="@deleted.invalid",
            personal_data_erased_at__isnull=True,
        )
        .order_by("id")
    )
    finished = failed = last_id = 0
    while batch := list(
        pending.filter(id__gt=last_id).values_list("id", flat=True)[
            :_FINISH_BATCH
        ]
    ):
        last_id = batch[-1]
        try:
            with transaction.atomic():
                erase_carrier_data(batch, buyer_values={})
                _erase_copies(_buyer_values(batch), emails=True)
                _clear_and_stamp(batch)
        except DatabaseError:
            logger.exception(
                "Finishing an earlier erasure failed for orders %s..%s",
                batch[0],
                last_id,
            )
            failed += len(batch)
            continue
        finished += len(batch)
    return finished, failed


def _buyer_values(order_ids: list[int]) -> dict[int, list[str]]:
    """Each order's email, name, phone (also its national ten digits, as a
    carrier or a note writes it) and typed cancel reason, and the name,
    email (the order's when it was sent, which the order may since have
    changed) and reason of its withdrawal statements, and every address its
    emails went to (one staff corrected since), the texts its copies are
    found by."""

    found: dict[int, list[object]] = {}
    for order_id, email, first, last, phone, reason in (
        Order.objects.all_with_deleted()
        .filter(id__in=order_ids)
        .values_list(
            "id",
            "email",
            "first_name",
            "last_name",
            "phone",
            "metadata__cancellation__reason",
        )
    ):
        found[order_id] = [
            reason if isinstance(reason, str) else "",
            email,
            f"{first} {last}".strip(),
            str(phone or ""),
            str(phone or "")[-10:],
        ]
    for order_id, full_name, email, reason in OrderWithdrawal.objects.filter(
        order_id__in=order_ids
    ).values_list("order_id", "full_name", "email", "reason"):
        found.setdefault(order_id, []).extend((full_name, email, reason))
    for order_id, value in OrderHistory.objects.filter(
        order_id__in=order_ids, change_type="NOTE"
    ).values_list("order_id", "new_value"):
        found.setdefault(order_id, []).extend(
            [value["to"]]
            if NOTE_OF_EMAIL in value
            else _EMAILED_TO.findall(value["note"])
        )
    # Sorted once over all of an order's values, longest first: a name
    # inside a statement's reason must not be cut out before the reason.
    return {
        order_id: texts
        for order_id, raw in found.items()
        if (texts := redaction_texts(*raw))
    }


def _redacted_copy(value: Any, texts: list[str], *, emails: bool) -> Any:
    """*value* without the buyer's *texts*. A note about an email
    (``NOTE_OF_EMAIL``) has them in its text and its address alone; the rest
    are codes the order's page reads, which a typed cancel reason can equal. A
    note about a payment attempt (``NOTE_OF_ATTEMPT``) is codes alone."""
    if isinstance(value, dict) and NOTE_OF_ATTEMPT in value:
        return value
    if not (isinstance(value, dict) and NOTE_OF_EMAIL in value):
        return redact(value, texts, emails=emails)
    return value | {
        key: redact(value[key], texts, emails=emails) for key in ("note", "to")
    }


def _erase_copies(values: dict[int, list[str]], *, emails: bool = False) -> int:
    """Remove the buyer's values from the free text the order's own records
    copy them into: its history (``OrderHistory``: "email sent to <their
    address>", a refund's reason), the stock log of restocked lines, the
    refund attempts, the ledger rows and staff's note on a withdrawal. The
    carriers' copies are in their
    own records; the order's own are its ``PERSONAL_FIELDS`` and
    ``PERSONAL_METADATA``. With *emails*, every email address in them goes
    too, for an order whose buyer's address is already gone."""

    changed = 0
    for model, columns in (
        (OrderHistory, ("new_value", "previous_value")),
        (StockLog, ("reason",)),
        (RefundAttempt, ("reason",)),
        (PaymentTransaction, ("description",)),
        (OrderWithdrawal, ("staff_note",)),
    ):
        for row in model.objects.filter(order_id__in=values):
            update = {}
            for column in columns:
                value = getattr(row, column)
                redacted = _redacted_copy(
                    value, values[row.order_id], emails=emails
                )
                if redacted != value:
                    update[column] = redacted
            if update:
                model.objects.filter(pk=row.pk).update(**update)
                changed += 1
    return changed
