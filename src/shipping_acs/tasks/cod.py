"""ACS cash-on-delivery tasks: payout reconciliation and the unremitted-COD alert."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from emails import send
from order.models.history import OrderHistory
from order.models.order import Order
from shipping_acs.attention import unremitted_cod_shipments
from shipping_acs.emails import UnremittedCod
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsRetryableError,
)
from shipping_acs.models import AcsShipment
from shipping_acs.services.cod import AcsCod
from shipping_acs.tasks import common
from tenant.celery import TenantTask

logger = logging.getLogger(__name__)


def unprinted_rows(voucher_numbers: list[str] | None = None) -> list[dict]:
    """Order/voucher pairs for vouchers still awaiting a printed label.

    ``voucher_numbers`` scopes the lookup to the vouchers ACS itself
    named in a rejection; without it the local ``label_printed_at``
    mirror decides. ACS is authoritative, so its list wins when present.
    """
    queryset = AcsShipment.objects.real().filter(
        voucher_no__isnull=False,
        pickup_list__isnull=True,
        shipment_state=AcsShipmentState.NEW,
    )
    if voucher_numbers:
        queryset = queryset.filter(voucher_no__in=voucher_numbers)
    else:
        queryset = queryset.filter(label_printed_at__isnull=True)

    return [
        {"voucher_no": s.voucher_no, "order_id": s.order_id}
        for s in queryset.order_by("order_id")
    ]


def note_unprinted_on_orders(rows: list[dict], *, acs_message: str) -> None:
    """Record the pickup-list block on each order it holds back.

    The order page is where staff look when a customer asks why their
    parcel has not moved. Nobody is emailed: ACS collects a printed
    parcel whether or not a manifest was issued, so a refused list is
    bookkeeping, not an incident.
    """
    orders = Order.objects.in_bulk([row["order_id"] for row in rows])
    for row in rows:
        order = orders.get(row["order_id"])
        if order is None:
            continue
        OrderHistory.log_note(
            order=order,
            note=(
                f"ACS refused today's pickup list: voucher "
                f"{row['voucher_no']} has no printed label"
                + (f" (ACS: {acs_message})" if acs_message else "")
                + ". Print its label (ACS shipments → Print labels for "
                "selected shipments), then press Issue ACS pickup list now."
            ),
        )


def _unremitted_cod_rows(older_than_days: int) -> list[dict]:
    """COD parcels ACS delivered but never remitted the cash for, as the
    rows the alert lists. The rule is
    :func:`shipping_acs.attention.unremitted_cod_shipments`, shared with
    the dashboard counter."""
    before = timezone.now() - timedelta(days=older_than_days)

    rows = []
    for shipment in (
        unremitted_cod_shipments(before)
        .select_related("order")
        .order_by("delivery_date")
    ):
        delivered = shipment.delivery_date
        # The rule selects by ``delivery_date__lt``, which no row without
        # a delivery date matches.
        if delivered is None:
            continue
        rows.append(
            {
                "order_id": shipment.order_id,
                "voucher_no": shipment.voucher_no,
                "cod_amount": str(shipment.cod_amount),
                "delivered_on": delivered.date().isoformat(),
                "days_since_delivery": (timezone.now() - delivered).days,
                "order_status": getattr(shipment.order, "status", None),
                "payment_status": getattr(
                    shipment.order, "payment_status", None
                ),
            }
        )
    return rows


@shared_task(
    name="shipping_acs.tasks.alert_unremitted_cod_payouts",
    bind=True,
    base=TenantTask,
)
def alert_unremitted_cod_payouts(self) -> dict[str, Any]:
    """Report COD money ACS delivered against but never paid out.

    The measured ACS remittance lag is ~4 days (vouchers 9803465770 and
    9803475172, both delivered 2026-09-03 and remitted 2026-09-07), so
    the default threshold leaves headroom and fires only on genuinely
    overdue money rather than on the normal wait.
    """
    if common.skip_if_acs_unconfigured("alert_unremitted_cod_payouts"):
        return {"status": "skipped_unconfigured"}

    older_than_days = settings.ACS_COD_REMITTANCE_ALERT_DAYS
    rows = _unremitted_cod_rows(older_than_days)
    if not rows:
        logger.info(
            "alert_unremitted_cod_payouts: every COD parcel delivered more "
            "than %s day(s) ago has been remitted",
            older_than_days,
        )
        return {"status": "ok", "unremitted": 0}

    # One structured line naming every parcel: the whole point is that
    # "ACS owes you money" is only actionable with the voucher numbers.
    logger.warning(
        "alert_unremitted_cod_payouts: %s COD parcel(s) delivered over %s "
        "day(s) ago with no ACS payout — %s",
        len(rows),
        older_than_days,
        rows,
    )

    try:
        sent = send.was_sent(
            send.send_email(
                "ops.unremitted_cod",
                UnremittedCod(rows=rows, older_than_days=older_than_days),
            )
        )
    except Exception as exc:
        logger.error(
            "alert_unremitted_cod_payouts: failed to send the alert for %s "
            "parcel(s): %s",
            len(rows),
            exc,
        )
        return {"status": "ok", "unremitted": len(rows), "alerted": 0}

    return {
        "status": "ok",
        "unremitted": len(rows),
        "alerted": len(rows) if sent else 0,
    }


@shared_task(
    name="shipping_acs.tasks.reconcile_acs_cod_payouts",
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError,),
    retry_backoff=True,
    retry_backoff_max=3600,
    max_retries=3,
)
def reconcile_acs_cod_payouts(self) -> dict[str, int]:
    """Pull yesterday's COD payouts and upsert AcsCodPayout rows.

    Scheduled daily via Celery beat (``reconcile-acs-cod-payouts``)
    after midnight Athens time so the data set is finalised.
    Idempotent on (voucher_no, cod_payment_date).

    ``cod_payment_date`` defaults to **yesterday** (Athens time) — ACS
    rejects an empty ``COD_Payment_Date`` with ``"Error fill data"`` and
    the beat schedule fires at 02:30 Europe/Athens, by which point
    yesterday's data is finalised on ACS' side.
    """
    if common.skip_if_acs_unconfigured("reconcile_acs_cod_payouts"):
        return {"upserted": 0, "linked": 0, "skipped": 0}

    yesterday = (timezone.localtime() - timedelta(days=1)).date()
    # silent_for_customer: the payment-flip and DELIVERED → COMPLETED
    # advance are internal bookkeeping — the customer already received
    # the DELIVERED notification days earlier and paid the courier in
    # person, so a "completed" email now adds nothing (site-owner
    # decision 2026-07-11: COD reconcile must never email customers).
    result = AcsCod.reconcile_cod_payouts(
        cod_payment_date=yesterday, silent_for_customer=True
    )
    # ``extra=result`` would crash because ``result['created'/'updated']``
    # collide with built-in ``LogRecord`` attributes. Namespace under a
    # wrapper key so the structured fields stay queryable.
    logger.info(
        "ACS COD reconciliation complete: %s",
        result,
        extra={"counters": result},
    )
    return result
