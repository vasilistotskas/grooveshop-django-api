"""ACS voucher tasks: create a voucher for an order, issue the held ones."""

from __future__ import annotations

import logging
from typing import Any

from celery import shared_task
from django.conf import settings
from django.db.models import F
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from order.models.order import Order
from shipping import alerts as shipping_alerts
from shipping.exceptions import (
    ShipmentAwaitingPaymentError,
    ShipmentNotNeededError,
    VoucherNotRequestedError,
)
from shipping.voucher_requests import remedy_with_a_button
from shipping_acs import voucher_hold
from shipping_acs.attention import (
    voucher_requests_held,
)
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsConfigError,
    AcsRetryableError,
    AcsUndocumentedHttpError,
    AcsVoucherRequestHeldError,
    AcsVoucherRequestUnknownError,
)
from shipping_acs.models import AcsShipment
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.tasks import common
from tenant.celery import TenantTask

logger = logging.getLogger(__name__)


@shared_task(
    name="shipping_acs.tasks.create_acs_voucher_for_order",
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError, ConnectionError),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
)
def create_acs_voucher_for_order(self, order_id: int) -> dict[str, Any]:
    """Issue an ACS voucher for ``order_id``."""
    try:
        # A deleted one too: it is there, and ships nothing.
        order = Order.objects.all_with_deleted().get(id=order_id)
    except Order.DoesNotExist as exc:
        # Defensive retry: the dispatcher already wraps with
        # ``transaction.on_commit``, but a stale-replica read or a
        # connection pool serving an in-flight transaction can still
        # surface DoesNotExist briefly. Without this, prod order 47
        # was permanently marooned in voucher=pending. Cap retries at
        # 3 (~30s total with backoff) so a genuinely-missing order
        # doesn't loop forever.
        if self.request.retries < 3:
            logger.warning(
                "Order %s not yet visible — retrying ACS voucher creation "
                "(attempt %s/3)",
                order_id,
                self.request.retries + 1,
            )
            raise self.retry(exc=exc, countdown=5 * (self.request.retries + 1))
        logger.error("Order %s not found for ACS voucher creation", order_id)
        return {"status": "order_not_found", "order_id": order_id}

    try:
        shipment = AcsVoucherMinting.create_voucher_for_order(order)
    except ShipmentAwaitingPaymentError as exc:
        # Not a failure: the payment webhook dispatches this task again
        # once the shopper pays. No retry, no "creation failed" alert.
        logger.warning(
            "ACS voucher not created for order %s: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {"status": "awaiting_payment", "order_id": order_id}
    except ShipmentNotNeededError as exc:
        # Not a failure: the order was canceled or refunded while the
        # request waited (a retry's backoff, a held request). Nothing is
        # to ship, so no retry and no "creation failed" alert.
        logger.warning(
            "ACS voucher not created for order %s: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {"status": "not_needed", "order_id": order_id}
    except VoucherNotRequestedError as exc:
        # Not a failure: staff sent the order another way while the request
        # waited. No retry and no alert, only a note on the order.
        logger.warning(
            "ACS voucher not created for order %s: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        shipping_alerts.note_voucher_not_requested(
            order_id, carrier="ACS", why=exc.why
        )
        return {"status": "not_requested", "order_id": order_id}
    except AcsConfigError as exc:
        # The tenant has no ACS credentials. AcsConfigError is a SIBLING
        # of AcsAPIError, not a subclass, so it matched neither the
        # retry policy nor the alert branch below and the task simply
        # died: the customer has a confirmed order with stock already
        # decremented, no parcel, and nothing anywhere says so.
        # check_stale_acs_shipments cannot surface it either — it keys
        # off shipments that already have tracking events.
        #
        # Retrying is pointless (credentials do not appear on their own),
        # so alert loudly and stop. This is the failure mode a tenant
        # hits when payment credentials were backfilled but carrier ones
        # were not.

        logger.error(
            "ACS not configured for this tenant — order %s has no "
            "voucher and no retry is possible: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        shipping_alerts.alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="ACS",
            error=format_lazy(
                _("ACS credentials missing for this store: {error}"),
                error=exc,
            ),
            remedy=remedy_with_a_button(
                order_id,
                _(
                    "Add the store's ACS credentials, then press “Issue ACS "
                    "voucher now” on the order's ACS shipment."
                ),
                anyway=_("Add the store's ACS credentials."),
            ),
        )
        return {
            "status": "acs_not_configured",
            "order_id": order_id,
            "message": str(exc),
        }
    except AcsVoucherRequestUnknownError as exc:
        # The request may have reached ACS and its answer was lost, now
        # or earlier: ACS may hold a voucher. The service alerted staff
        # when the state began; nothing here may send another request.
        logger.warning(
            "ACS voucher request for order %s has an unknown outcome: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {
            "status": "voucher_request_unknown",
            "order_id": order_id,
            "message": str(exc),
        }
    except AcsVoucherRequestHeldError as exc:
        # Not sent: ACS is failing and the store's voucher requests
        # wait (``shipping_acs.voucher_hold``). No retry from here: a
        # hold outlasts this task's retries, and
        # ``issue_held_acs_vouchers`` sends the order once ACS answers.
        logger.info(
            "ACS voucher request for order %s is held: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {
            "status": "voucher_request_held",
            "order_id": order_id,
            "message": str(exc),
        }
    except AcsRetryableError:
        # Never reached ACS (a connection never made, the request cap,
        # 403 / 406). Re-raise so Celery's autoretry_for handles it —
        # AcsRetryableError subclasses AcsAPIError, so the broader
        # handler below would otherwise swallow it as a permanent
        # business error. A lost answer never gets here: the service
        # turns it into AcsVoucherRequestUnknownError.
        raise
    except AcsUndocumentedHttpError as exc:
        # An HTTP 4xx that is not ACS's own answer (a proxy's, a
        # gateway's): no voucher was made, and nothing was said about
        # the order. While a hold is in force the service left a held
        # order held, and ``issue_held_acs_vouchers`` sends it again.
        if voucher_requests_held().filter(order_id=order_id).exists():
            logger.warning(
                "ACS voucher request for order %s was answered by "
                "something that is not ACS; it stays held: %s",
                order_id,
                exc,
                extra={"order_id": order_id, "http_status": exc.http_status},
            )
            return {
                "status": "voucher_request_held",
                "order_id": order_id,
                "message": str(exc),
            }
        # Nothing sends any other order again by itself (one that was
        # not held, or was held with no hold in force any more), so
        # staff are told, and not to fix an address that nobody refused.

        logger.error(
            "ACS voucher request for order %s was answered by something "
            "that is not ACS: %s",
            order_id,
            exc,
            extra={"order_id": order_id, "http_status": exc.http_status},
        )
        shipping_alerts.alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="ACS",
            error=str(exc),
            remedy=remedy_with_a_button(
                order_id,
                _(
                    "The answer did not come from ACS itself, so ACS refused "
                    "nothing about the order. Press “Issue ACS voucher now” "
                    "on the order's ACS shipment to send the request again."
                ),
            ),
        )
        return {
            "status": "acs_api_error",
            "order_id": order_id,
            "message": str(exc),
        }
    except AcsAPIError as exc:
        # Business error (bad address, unacceptable destination
        # station, …) — permanent, no retry. Tell a human immediately:
        # the customer has checked out and is waiting (prod order 143
        # stranded invisibly for 10 days on exactly this path).

        logger.error(
            "ACS business error for order %s: %s",
            order_id,
            exc,
            extra={
                "order_id": order_id,
                "alias": exc.alias,
                "http_status": exc.http_status,
            },
        )
        shipping_alerts.alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="ACS",
            error=str(exc),
            remedy=remedy_with_a_button(
                order_id,
                _(
                    "Fix the address on the order, then press “Issue ACS "
                    "voucher now” on the order's ACS shipment."
                ),
            ),
        )
        return {
            "status": "acs_api_error",
            "order_id": order_id,
            "message": str(exc),
        }

    logger.info(
        "ACS voucher created for order %s: voucher_no=%s",
        order_id,
        shipment.voucher_no,
        extra={"order_id": order_id, "voucher_no": shipment.voucher_no},
    )
    return {
        "status": "ok",
        "order_id": order_id,
        "voucher_no": shipment.voucher_no,
    }


@shared_task(name="shipping_acs.tasks.issue_held_acs_vouchers", base=TenantTask)
def issue_held_acs_vouchers(*, max_per_run: int = 80) -> dict[str, Any]:
    """Send the voucher requests that waited while ACS was failing.

    The only retry of a held request: ``create_acs_voucher_for_order``
    ends as ``voucher_request_held`` without using its own retries, which
    a real outage outlasts. Three cases, by the store's voucher hold
    (``shipping_acs.voucher_hold``):

    * **closed**: once ``AcsVoucherHold.retry_after`` has passed, ask ACS
      one read. No answer, nothing else is sent. An answer allows one
      request first.
    * **one request first**: dispatch one held request, unless one is
      already in flight. Its voucher ends the hold; a lost answer closes
      it again and doubles the wait.
    * **no hold**: dispatch every held request, at most ``max_per_run`` a
      run and spaced like the tracking polls
      (``ACS_POLL_DISPATCH_SPACING_SECONDS``: 80 take 280 s at the
      defaults, inside the 5-minute tick), so they do not queue for a
      request slot and exhaust their retries on it.

    **Which request goes first**: the one this sweep tried longest ago,
    never tried before all others, then the one held longest. The sweep
    records its choice (``voucher_request_retried_at``) before it
    dispatches, so whatever becomes of that request, even one that never
    runs or is refused before its claim on every attempt, the next tick
    chooses another and no order keeps the rest waiting behind it.

    No retry policy: the next tick is the retry.
    """
    if common.skip_if_acs_unconfigured("issue_held_acs_vouchers"):
        return {"status": "skipped_unconfigured"}

    hold = voucher_hold.in_force()
    if hold is not None and hold.trial_allowed_at is None:
        if (
            timezone.now() < hold.retry_after
            or not AcsMintClaims.acs_answers_a_read()
        ):
            return {"status": "held", "dispatched": 0}
        voucher_hold.allow_trial()
        hold = voucher_hold.in_force()

    if hold is None:
        status, limit = "open", max_per_run
    elif hold.holds(timezone.now()):
        # Closed again meanwhile, or the one request is in flight.
        return {"status": "one_request_first", "dispatched": 0}
    else:
        status, limit = "one_request_first", 1

    chosen = list(
        voucher_requests_held()
        .order_by(
            F("voucher_request_retried_at").asc(nulls_first=True),
            "voucher_request_held_at",
            "pk",
        )
        .values_list("pk", "order_id")[:limit]
    )
    AcsShipment.objects.filter(pk__in=[pk for pk, _order_id in chosen]).update(
        voucher_request_retried_at=timezone.now()
    )
    order_ids = [order_id for _pk, order_id in chosen]
    spacing = settings.ACS_POLL_DISPATCH_SPACING_SECONDS
    for index, order_id in enumerate(order_ids):
        create_acs_voucher_for_order.apply_async(
            args=[order_id], countdown=index * spacing
        )
    if order_ids:
        logger.info(
            "issue_held_acs_vouchers: %s held voucher request(s) dispatched "
            "(%s)",
            len(order_ids),
            status,
        )
    return {"status": status, "dispatched": len(order_ids)}
