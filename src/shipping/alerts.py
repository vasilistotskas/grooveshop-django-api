"""Carrier-agnostic operational alerts for the shipping layer.

Shipment-creation business errors (bad address, unacceptable
destination station, invalid locker id, …) are permanent: the carrier
task logs them and gives up, the shipment strands in
``pending_creation`` and the order in PENDING — with the customer
silently waiting. Prod order 143 sat like that for 10 days
(2026-07-01 → 2026-07-11) because the only signal was a
``logger.error`` nobody reads. These alerts make the failure loud the
moment it happens; the per-carrier staleness digests are the backstop.

Multi-tenant: these are MERCHANT-operations mails ("fix the address
and re-dispatch"). They are email types (``shipping.emails``), so the
pipeline sends them to the owning store's operators, honours the store's
switch for each, and skips them (logged) when the store has no contact
address. A muted alert is still logged, and each kind that carries money
or a stuck parcel has a counter on the dashboard's "Needs attention"
list (``admin.dashboard.store.queries``), so muting the email never hides
the work.
"""

from __future__ import annotations

import logging

from django.utils import translation
from django.utils.translation import gettext
from django_stubs_ext import StrOrPromise

from core.utils.i18n import store_language
from emails.send import send_email, was_sent
from order.models.history import OrderHistory
from order.models.order import Order
from shipping.emails import (
    ShipmentRejected,
    VoucherNotCanceled,
    WebhookFailed,
)

logger = logging.getLogger(__name__)


def _note_on_order(order_id: int, note: str) -> None:
    """Best-effort ``OrderHistory`` note for an order-scoped alert."""

    try:
        order = Order.objects.filter(pk=order_id).first()
        if order is not None:
            OrderHistory.log_note(order=order, note=note)
    except Exception:
        logger.exception(
            "Could not record the operational alert on order %s", order_id
        )


def _email_operators(kind: str, alert: object, *, about: str) -> None:
    """Send *alert*, best-effort: a send that fails or reaches nobody is
    logged with what it was *about*, and never fails the calling task."""
    try:
        if not was_sent(send_email(kind, alert)):
            logger.warning(
                "%s: muted or no recipients configured — %s not emailed",
                kind,
                about,
            )
    except Exception as exc:
        logger.error("%s: email send failed for %s: %s", kind, about, exc)


def note_voucher_not_requested(
    order_id: int, *, carrier: str, why: StrOrPromise
) -> None:
    """Say on the order why its courier was not asked for a voucher
    (``VoucherNotRequestedError``). A note and no email: nothing failed."""
    with translation.override(store_language()):
        note = gettext("{carrier} was not asked for a voucher. {why}").format(
            carrier=carrier, why=why
        )
    _note_on_order(order_id, note)


def alert_admins_shipment_creation_failed(
    *, order_id: int, carrier: str, error: StrOrPromise, remedy: StrOrPromise
) -> None:
    """Tell the tenant's operators that a courier rejected the shipment.

    Two records, because they serve different moments: the email reaches
    an inbox now, and an ``OrderHistory`` note stays on the order, which
    is where staff look when the customer asks where the parcel is (prod
    order 316, 2026-09-24: the alert went out, the order page said
    nothing). ``remedy`` is the carrier's own next step — only the
    carrier knows which admin action re-dispatches it, and whether that
    action still does (``shipping.voucher_requests.remedy_with_a_button``).

    Best-effort: neither an SMTP nor a database failure may mask the
    original carrier error or fail the calling task — the task's own
    error handling and return value stay authoritative.
    """
    # The note is written once and read by the store's staff.
    with translation.override(store_language()):
        note = gettext(
            "{carrier} shipment creation failed: {error}. {remedy}"
        ).format(carrier=carrier, error=error, remedy=remedy)
    _note_on_order(order_id, note)
    _email_operators(
        "ops.shipment_rejected",
        ShipmentRejected(
            order_id=order_id, carrier=carrier, error=error, remedy=remedy
        ),
        about=f"order={order_id} carrier={carrier}",
    )


def alert_admins_voucher_not_canceled(
    *,
    order_id: int,
    carrier: str,
    number: str,
    error: str,
    remedy: StrOrPromise,
) -> None:
    """Tell the tenant's operators that a courier kept the voucher of an order
    deleted while it was asked for one. The email is the whole record they
    read: the history of a deleted order has no page.

    Best-effort: the shipment holds the number already.
    """
    _email_operators(
        "ops.voucher_not_canceled",
        VoucherNotCanceled(
            order_id=order_id,
            carrier=carrier,
            number=number,
            error=error,
            remedy=remedy,
        ),
        about=f"order={order_id} carrier={carrier} voucher={number or '?'}",
    )


def alert_admins_webhook_processing_failed(
    *, carrier: str, message_id: str, error: str
) -> None:
    """Email the tenant's operators that a verified carrier webhook
    could not be applied.

    The HTTP endpoint already returned 200 (so the carrier will not
    retry) before the async apply failed on an unexpected payload shape,
    so the event is otherwise lost — a missed state transition (e.g. a
    ``delivered`` → COD-paid flip) with no other signal. Same "make the
    silent drop loud" intent as :func:`alert_admins_shipment_creation_failed`.

    Best-effort: an SMTP failure must never fail the calling task.
    """
    _email_operators(
        "ops.webhook_failed",
        WebhookFailed(carrier=carrier, message_id=message_id, error=error),
        about=f"carrier={carrier} message={message_id}",
    )
