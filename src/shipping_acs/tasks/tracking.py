"""ACS tracking tasks: poll batches and shipments, stale-shipment alert, arrival notice."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from celery import shared_task
from django.conf import settings
from django.core import cache as django_cache
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from core.retry import MAIL_TRANSIENT_ERRORS
from emails import send
from notification.enum import (
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationPriorityEnum,
    NotificationTypeEnum,
)
from notification.services import create_user_notification
from order.enum.status import STATUSES_NO_REPORT_MOVES, OrderStatus
from order.models.invoice import Invoice
from order.models.order import Order
from order.storefront_links import account_order_path
from shipping.followed_parcel import follows_another_parcel_q
from shipping_acs import poll_schedule
from shipping_acs.attention import (
    stale_shipment_q,
    stale_threshold_days,
)
from shipping_acs.emails import StaleShipments
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsRetryableError,
)
from shipping_acs.models import AcsShipment
from shipping_acs.models.shipment import BACK_IN_STORE
from shipping_acs.services.tracking import AcsTracking
from shipping_acs.tasks import common
from tenant.celery import TenantTask

logger = logging.getLogger(__name__)

# Distributed mutex key + TTL for the polling-batch dispatcher.
# TTL is shorter than the 15-minute beat tick so a crashed worker
# can't permanently block the next run — autoexpiry releases the
# lock after 13 minutes if our ``finally`` block didn't fire.
_POLL_BATCH_LOCK_KEY = "acs:poll_batch:lock"


_POLL_BATCH_LOCK_TTL = 13 * 60  # 13 minutes


def watched_return_q() -> Q:
    """Shipments of finished orders to keep following, as a ``Q`` on
    ``AcsShipment``: the order's receipt still stands in myDATA with its
    movement, and where the parcel ends decides whether it owes a return
    receipt. One on its way back to the store, or the parcel of a canceled
    order that could not be stopped, for ``RETURNED_PARCEL_WATCH_DAYS`` after
    the order's last status."""
    return Q(
        Q(shipment_state=AcsShipmentState.RETURNED)
        | Q(order__status=OrderStatus.CANCELED),
        order__status_updated_at__gte=timezone.now()
        - timedelta(days=settings.RETURNED_PARCEL_WATCH_DAYS),
        order__in=Invoice.objects.declaring_a_movement().values("order"),
    )


def watched_replaced_q() -> Q:
    """Shipments to keep following although their order is over, as a ``Q`` on
    ``AcsShipment``: the order follows another parcel, so its status says
    nothing of where this one ended. Until ACS has said nothing new of it for
    ``RETURNED_PARCEL_WATCH_DAYS``: no event, and no change of its summary,
    which can move without one."""
    since = timezone.now() - timedelta(days=settings.RETURNED_PARCEL_WATCH_DAYS)
    return (
        Q(last_event_at__gte=since)
        | Q(summary_changed_at__gte=since)
        | Q(created_at__gte=since)
    ) & Q(
        Exists(
            Order.objects.filter(
                follows_another_parcel_q(), pk=OuterRef("order_id")
            )
        )
    )


@shared_task(
    name="shipping_acs.tasks.poll_acs_tracking_batch",
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError,),
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=3,
)
def poll_acs_tracking_batch(self) -> dict[str, int]:
    """Dispatch per-shipment poll tasks for the non-terminal shipments due.

    A shipment is due when its ``next_poll_at`` falls before the next
    run (``shipping_acs.poll_schedule``); never polled is due first.

    The number of calls in flight is bounded where they are made, by the
    per-account slots in ``shipping_acs.concurrency``, not here. The
    dispatch spacing (``ACS_POLL_DISPATCH_SPACING_SECONDS``) only paces
    the fan-out to what those slots can serve, so the polls do not all
    queue for a slot at once and exhaust their wait, and a run dispatches
    no more than fit before the next run (``batch_capacity``). Each poll
    expires at the next run: one not started by then is dispatched again
    by that run instead of beside it. A shipment left over waits for the
    next run, logged.

    Concurrency-safe via a Redis-backed ``cache.add`` mutex: with
    ``celery-beat`` enqueuing into a shared RabbitMQ queue and the
    HPA running multiple worker pods, two consumers could otherwise
    each dequeue this beat task and each dispatch the full 200-task
    fan-out, doubling the load on the slots. The mutex makes the batch
    single-flight cluster-wide.
    """
    if common.skip_if_acs_unconfigured("poll_acs_tracking_batch"):
        return {"dispatched": 0, "skipped": True}

    # ``cache.add`` is atomic on Redis (SET NX with TTL) — only one
    # worker per cluster wins the lock per beat tick.
    if not django_cache.cache.add(
        _POLL_BATCH_LOCK_KEY, 1, _POLL_BATCH_LOCK_TTL
    ):
        logger.info(
            "poll_acs_tracking_batch: another worker holds the lock — "
            "skipping this tick."
        )
        return {"dispatched": 0, "skipped": True}

    try:
        interval = poll_schedule.poll_interval()
        capacity = poll_schedule.batch_capacity()
        due_before = timezone.now() + interval
        candidates = list(
            AcsShipment.objects.real()
            .filter(voucher_no__isnull=False)
            .exclude(
                Q(
                    shipment_state__in=[
                        AcsShipmentState.PENDING_CREATION,
                        AcsShipmentState.DELIVERED,
                        AcsShipmentState.CANCELED,
                        AcsShipmentState.LOST,
                    ]
                )
                | Q(**BACK_IN_STORE)
                # A finished order has nothing left to track; a shipment
                # that never progressed past NEW would otherwise be
                # polled forever (prod order 56, COMPLETED since May).
                # Some are still followed (``watched_return_q``,
                # ``watched_replaced_q``).
                | (
                    (
                        Q(shipment_state=AcsShipmentState.RETURNED)
                        | Q(order__status__in=STATUSES_NO_REPORT_MOVES)
                    )
                    & ~watched_return_q()
                    & ~watched_replaced_q()
                )
            )
            .filter(
                Q(next_poll_at__isnull=True) | Q(next_poll_at__lt=due_before)
            )
            .order_by(F("next_poll_at").asc(nulls_first=True), "pk")
            .values_list("id", flat=True)[: capacity + 1]
        )
        if len(candidates) > capacity:
            logger.warning(
                "poll_acs_tracking_batch: more shipments due than the %s "
                "one run can poll; the rest wait for the next run.",
                capacity,
            )
            candidates = candidates[:capacity]

        spacing = settings.ACS_POLL_DISPATCH_SPACING_SECONDS
        expires = interval.total_seconds()
        for index, shipment_id in enumerate(candidates):
            poll_acs_tracking_one.apply_async(
                args=[shipment_id],
                countdown=index * spacing,
                expires=expires,
            )
        return {"dispatched": len(candidates)}
    finally:
        django_cache.cache.delete(_POLL_BATCH_LOCK_KEY)


@shared_task(name="shipping_acs.tasks.poll_acs_tracking_one", base=TenantTask)
def poll_acs_tracking_one(shipment_id: int) -> dict[str, Any]:
    """Poll a single AcsShipment's tracking details.

    Never retried: a poll that finds no free slot or cannot reach ACS
    leaves ``next_poll_at`` as it was, so the next run polls the
    shipment again. A Celery retry would only add to the next run's
    polls and queue for the same slots.
    """
    try:
        shipment = AcsShipment.objects.select_related("order").get(
            id=shipment_id
        )
    except AcsShipment.DoesNotExist:
        return {"status": "not_found", "shipment_id": shipment_id}

    try:
        shipment = AcsTracking.poll_shipment_tracking(shipment)
    except (AcsRetryableError, ConnectionError) as exc:
        # Before AcsAPIError, which AcsRetryableError subclasses.
        logger.warning(
            "ACS tracking poll deferred to the next run for shipment=%s: %s",
            shipment_id,
            exc,
        )
        return {"status": "deferred", "shipment_id": shipment_id}
    except AcsAPIError as exc:
        logger.warning(
            "ACS tracking poll failed for shipment=%s: %s",
            shipment_id,
            exc,
        )
        return {
            "status": "acs_api_error",
            "shipment_id": shipment_id,
            "message": str(exc),
        }

    return {
        "status": "ok",
        "shipment_id": shipment_id,
        "shipment_state": shipment.shipment_state,
    }


@shared_task(
    name="shipping_acs.tasks.check_stale_acs_shipments",
    bind=True,
    base=TenantTask,
)
def check_stale_acs_shipments(self) -> dict[str, Any]:
    """Alert admins about non-terminal shipments with no tracking movement.

    Two staleness classes are reported (real prod cases, 2026-07-11):

    * **Stale tracking** — voucher exists, state non-terminal, and no
      tracking event for ``settings.ACS_STALE_SHIPMENT_DAYS`` days
      (falling back to ``created_at`` when no event was ever
      recorded). Caught: a parcel stuck at the destination station
      after a wrong-address delivery failure; a voucher sitting in
      ``new`` for 50 days because the parcel was never handed over.
    * **Stranded mint** — ``pending_creation`` for over 24 hours.
      Voucher creation normally completes in seconds; a day-old
      pending row means the mint task failed permanently or was lost
      (order 143 stranded 10 days). The immediate mint-failure alert
      (``shipping.alerts``) is the fast path; this digest is the
      backstop for failures where no exception handler ran.

    Mirrors ``product.tasks.check_low_stock_products``: rows are
    claimed atomically (``stale_alert_sent=True``) before the email so
    concurrent runs can't double-send, and the claim is released when
    the email cannot be sent. The flag is re-armed by
    ``AcsTracking.poll_shipment_tracking`` when a new event arrives, so
    a shipment that moves and stalls again alerts afresh.

    Alerted shipments keep polling — the alert asks a human to either
    chase the parcel with ACS or retire the row via the admin action
    ("Retire selected shipments"), which sets a terminal state and
    thereby stops the poller.

    The classes are :func:`shipping_acs.attention.stale_shipment_q`, which
    the dashboard counter reads too. A store that switched off
    ``ops.stale_shipments`` gets no email and keeps no claim, and keeps
    the count.
    """
    threshold_days = stale_threshold_days()
    now = timezone.now()

    with transaction.atomic():
        shipment_ids = list(
            # ``of=("self",)``: lock only the shipment rows — the order /
            # pay-way join in the rule sits on the nullable side of an
            # outer join, which PostgreSQL refuses to lock FOR UPDATE.
            AcsShipment.objects.real()
            .select_for_update(skip_locked=True, of=("self",))
            .filter(stale_alert_sent=False)
            .filter(stale_shipment_q(now, threshold_days))
            .values_list("id", flat=True)
        )
        if not shipment_ids:
            return {"alerted": 0}
        AcsShipment.objects.filter(id__in=shipment_ids).update(
            stale_alert_sent=True
        )

    shipments = list(
        AcsShipment.objects.filter(id__in=shipment_ids)
        .select_related("order")
        # Explicit: parcels created in the same instant would otherwise
        # come out of the database in any order, so the digest differed
        # from one run to the next.
        .order_by("-created_at", "id")
    )

    try:
        deliveries = send.send_email(
            "ops.stale_shipments",
            StaleShipments(
                shipments=shipments, threshold_days=threshold_days, as_of=now
            ),
        )
    except Exception as exc:
        logger.exception(
            "check_stale_acs_shipments: failed to send alert email",
        )
        AcsShipment.objects.filter(id__in=shipment_ids).update(
            stale_alert_sent=False
        )
        return {"alerted": 0, "error": str(exc)}
    if not send.was_sent(deliveries):
        # Switched off by the store, nobody to write to, or ACS off: release
        # the claim, so the parcels are all in the first digest after the
        # store turns it back on, and the dashboard counts them meanwhile.
        reason = deliveries[0].status
        logger.warning(
            "check_stale_acs_shipments: not sent (%s) — rolling back claim",
            reason,
        )
        AcsShipment.objects.filter(id__in=shipment_ids).update(
            stale_alert_sent=False
        )
        return {"alerted": 0, "reason": reason}

    logger.info(
        "Stale ACS shipment alert sent for %s shipment(s): %s",
        len(shipment_ids),
        shipment_ids,
    )
    return {"alerted": len(shipment_ids), "ids": shipment_ids}


@shared_task(
    name="shipping_acs.tasks.acs_send_arrival_notification",
    bind=True,
    base=TenantTask,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=3,
)
def acs_send_arrival_notification(self, shipment_id: int) -> dict[str, Any]:
    """Notify the customer that their parcel is out for delivery.

    Mirrors :func:`shipping_boxnow.tasks.boxnow_send_arrival_notification`
    in shape — emails + in-app notification.  Email templates live at
    ``core/templates/emails/order/acs_out_for_delivery.{html,txt}`` and
    are rendered with the order language; in-app notifications fan out
    through ``notification.services.create_user_notification``.

    Both side-effects are independent: a failure in one does not block
    the other.  On any unexpected exception Celery retries the whole
    task — both calls are idempotent enough for duplicate delivery to
    be acceptable.
    """
    try:
        shipment = AcsShipment.objects.select_related("order").get(
            id=shipment_id
        )
    except AcsShipment.DoesNotExist:
        logger.warning(
            "AcsShipment %s not found — cannot send arrival notification",
            shipment_id,
        )
        return {"status": "not_found", "shipment_id": shipment_id}

    order = shipment.order
    email_sent = send.was_sent(
        send.send_email("shipping.acs_out_for_delivery", shipment)
    )

    if order.user_id:
        translations: dict[str, dict[str, str]] = {
            "el": {
                "title": "Το πακέτο σας είναι καθ' οδόν",
                "message": (
                    f"Voucher: {shipment.voucher_no}. "
                    "Ο μεταφορέας θα επικοινωνήσει σύντομα."
                ),
            },
        }
        # The notification side-effect is best-effort — wrap so a fail
        # there doesn't roll back the email send (already committed).
        try:
            with transaction.atomic():
                create_user_notification(
                    user=order.user,
                    translations=translations,
                    kind=NotificationKindEnum.SUCCESS,
                    category=NotificationCategoryEnum.SHIPPING,
                    priority=NotificationPriorityEnum.HIGH,
                    notification_type=NotificationTypeEnum.ACS_OUT_FOR_DELIVERY,
                    link=account_order_path(order),
                )
        except Exception as exc:
            logger.warning(
                "ACS arrival in-app notification failed for order=%s: %s",
                order.id,
                exc,
            )

    return {
        "status": "sent" if email_sent else "email_not_sent",
        "order_id": order.id,
        "voucher_no": shipment.voucher_no,
    }
