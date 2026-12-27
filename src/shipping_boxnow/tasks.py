from __future__ import annotations

import logging
from collections import Counter
from datetime import timedelta
from typing import Any

from celery import shared_task
from django.conf import settings
from django.core import cache as django_cache
from django.db import connection
from django.db.models import Q
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from core.db.locks import LockWaitRanOut
from core.retention import delete_in_batches
from core.retry import MAIL_TRANSIENT_ERRORS
from emails import send as email_send
from notification.enum import (
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationPriorityEnum,
    NotificationTypeEnum,
)
from notification.services import create_user_notification
from order.enum.status import OrderStatus
from order.models.order import Order
from order.storefront_links import account_order_path
from shipping import alerts as shipping_alerts
from shipping.exceptions import (
    ShipmentAwaitingPaymentError,
    ShipmentNotNeededError,
    VoucherNotRequestedError,
)
from shipping.voucher_requests import remedy_with_a_button
from shipping_boxnow import catalogue as boxnow_catalogue
from shipping_boxnow import client as boxnow_client
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
    BoxNowAuthError,
    BoxNowCancelRefusedError,
    BoxNowConfigError,
    BoxNowRetryableError,
    BoxNowUnresolvedParcelError,
)
from shipping_boxnow.models import BoxNowParcelEvent, BoxNowShipment
from shipping_boxnow.models.shipment import TERMINAL_STATES
from shipping_boxnow.services import common
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from shipping_boxnow.services.lockers import BoxNowLockers
from shipping_boxnow.services.tracking import BoxNowTracking
from shipping_boxnow.services.uncertain import BoxNowUncertainCreation
from tenant.celery import TenantTask, run_for_all_tenants

logger = logging.getLogger(__name__)


class BoxNowTask(TenantTask):
    """A BoxNow task: its retry waits at least as long as BoxNow asked.

    Celery's ``autoretry_for`` and an explicit ``self.retry`` both land in
    :meth:`retry`, so a ``BoxNowRetryableError`` carrying a
    ``retry_after`` (a 429's ``Retry-After``) is retried no sooner than
    that, never on the shorter backoff alone.
    """

    def retry(self, *args: Any, **options: Any) -> Any:
        retry_after = getattr(options.get("exc"), "retry_after", None)
        if retry_after is not None:
            options["countdown"] = max(
                options.get("countdown") or 0, retry_after
            )
        return super().retry(*args, **options)


def _skip_if_boxnow_unconfigured(task_name: str) -> bool:
    """Return True (and log) when BoxNow has no credentials for this tenant.

    Fanout tasks (``run_for_all_tenants``) dispatch to every active
    tenant regardless of which carriers they've actually configured —
    an unconfigured tenant must be skipped cleanly here rather than
    letting ``BoxNowClient.__init__`` blow up with
    ``BoxNowConfigError`` partway through the task.
    """
    if common.is_configured():
        return False
    logger.info(
        "%s: BoxNow not configured for tenant=%s — skipping",
        task_name,
        getattr(connection, "schema_name", "public"),
    )
    return True


@shared_task(
    bind=True,
    base=BoxNowTask,
    autoretry_for=(BoxNowRetryableError, ConnectionError),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
)
def create_boxnow_shipment_for_order(self, order_id: int) -> dict[str, Any]:
    """Create a BoxNow delivery-request for an order.

    Idempotent: BoxNowShipmentCreation.create_shipment_for_order returns the
    existing shipment unchanged when it already has a parcel
    (``BoxNowShipment.has_parcel``), so retrying this task is safe.

    Returns a status dict that Celery stores as the task result.
    Transient (BoxNowRetryableError) failures are automatically retried
    up to 5 times with exponential backoff (max 600s between attempts).
    Business errors (BoxNowAPIError) are logged and returned without
    retrying — they require manual intervention (wrong locker ID, invalid
    phone, etc.).
    """
    try:
        # A deleted one too: it is there, and ships nothing.
        order = Order.objects.all_with_deleted().get(id=order_id)
    except Order.DoesNotExist as exc:
        # Defensive retry against the same race the ACS task hit on
        # prod order 47: ``ShippingService.dispatch_create_shipment_task``
        # now wraps in ``transaction.on_commit``, but a stale-replica
        # read can still surface DoesNotExist briefly. Cap at 3
        # attempts so a genuinely-missing order doesn't loop forever.
        if self.request.retries < 3:
            logger.warning(
                "Order %s not yet visible — retrying BoxNow shipment "
                "creation (attempt %s/3)",
                order_id,
                self.request.retries + 1,
            )
            raise self.retry(exc=exc, countdown=5 * (self.request.retries + 1))
        logger.error(
            "Order %s not found for BoxNow shipment creation", order_id
        )
        return {"status": "order_not_found", "order_id": order_id}

    try:
        shipment = BoxNowShipmentCreation.create_shipment_for_order(order)
    except ShipmentAwaitingPaymentError as exc:
        # Not a failure: the payment webhook dispatches this task again
        # once the shopper pays. No retry, no "creation failed" alert.
        logger.warning(
            "BoxNow shipment not created for order %s: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {"status": "awaiting_payment", "order_id": order_id}
    except ShipmentNotNeededError as exc:
        # Not a failure: the order's payment all went back while the
        # creation waited. Nothing is to ship: no retry, no alert.
        logger.warning(
            "BoxNow shipment not created for order %s: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {"status": "not_needed", "order_id": order_id}
    except VoucherNotRequestedError as exc:
        # Not a failure: staff sent the order another way while the request
        # waited. No retry and no alert, only a note on the order; and none
        # of a request BoxNow may have taken, whose parcel can still come.
        logger.warning(
            "BoxNow shipment not created for order %s: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        if not exc.asked_before:
            shipping_alerts.note_voucher_not_requested(
                order_id, carrier="BoxNow", why=exc.why
            )
        return {"status": "not_requested", "order_id": order_id}
    except BoxNowConfigError as exc:
        # The tenant has no BoxNow credentials. BoxNowConfigError is a
        # SIBLING of BoxNowAPIError, not a subclass, so it matched
        # neither the retry policy nor the alert branch below and the
        # task died unhandled: confirmed order, stock decremented, no
        # parcel, and nothing anywhere says so.
        #
        # Retrying cannot help — credentials do not appear on their own
        # — so alert and stop. This is what a tenant hits when payment
        # credentials were backfilled but carrier ones were not.
        logger.error(
            "BoxNow not configured for this tenant — order %s has no "
            "shipment and no retry is possible: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        shipping_alerts.alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="BoxNow",
            error=format_lazy(
                _("BoxNow credentials missing for this store: {error}"),
                error=exc,
            ),
            remedy=remedy_with_a_button(
                order_id,
                _(
                    "Add the store's BoxNow credentials, then press “Create "
                    "BoxNow parcel now” on the order's BoxNow shipment."
                ),
                anyway=_("Add the store's BoxNow credentials."),
            ),
        )
        return {
            "status": "boxnow_not_configured",
            "order_id": order_id,
            "message": str(exc),
        }
    except BoxNowUnresolvedParcelError as exc:
        # BoxNow may still hold a parcel staff have not dealt with: a new
        # one is not created over it, and a retry cannot change that. The
        # creation alert's usual remedy (fix the locker) would be wrong.
        logger.error(
            "BoxNow shipment not created for order %s: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        shipping_alerts.alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="BoxNow",
            error=str(exc),
            remedy=remedy_with_a_button(
                order_id,
                _(
                    "Check with BOX NOW for the parcel, cancel it there, then "
                    "press “Release the order's delivery lock” on the BoxNow "
                    "shipment and “Create BoxNow parcel now”."
                ),
                anyway=_(
                    "Check with BOX NOW for the parcel, cancel it there, then "
                    "press “Release the order's delivery lock” on the BoxNow "
                    "shipment."
                ),
            ),
        )
        BoxNowUncertainCreation.record_staff_alerted(order_id)
        return {
            "status": "unresolved_parcel",
            "order_id": order_id,
            "message": str(exc),
        }
    except BoxNowCancelRefusedError as exc:
        # The order is canceled: its cancel, not a creation, failed. The
        # creation alert's remedy ("Create BoxNow parcel now") is wrong
        # here, so staff get the cancel's record instead.
        BoxNowUncertainCreation.report_cancel_refused(order_id, exc.message)
        return {
            "status": "boxnow_cancel_refused",
            "order_id": order_id,
            "code": exc.code,
            "message": str(exc),
        }
    except BoxNowRetryableError:
        # Transient (HTTP 5xx / connection). Re-raise so Celery's autoretry_for
        # handles it — BoxNowRetryableError subclasses BoxNowAPIError, so the
        # handler below would otherwise swallow it as a permanent business
        # error and the retry policy would be dead code.
        raise
    except BoxNowAPIError as exc:
        if (
            isinstance(exc, BoxNowAuthError)
            and Order.objects.filter(
                pk=order_id, status=OrderStatus.CANCELED
            ).exists()
        ):
            # A canceled order's cancel could not be asked: its
            # uncertainty stays for the sweep, and staff hear about the
            # cancel, not a creation to retry.
            BoxNowUncertainCreation.report_cancel_refused(order_id, exc.message)
            return {
                "status": "boxnow_cancel_refused",
                "order_id": order_id,
                "code": exc.code,
                "message": str(exc),
            }
        # P-coded business error from BoxNow (e.g. P402 invalid locker,
        # P410 order number conflict). Do not retry — manual intervention
        # is required, so tell a human immediately (prod order 143 sat
        # invisible for 10 days on the equivalent ACS path).
        logger.error(
            "BoxNow business error for order %s: %s",
            order_id,
            exc,
            extra={
                "order_id": order_id,
                "boxnow_code": exc.code,
                "boxnow_status": exc.status_code,
            },
        )
        shipping_alerts.alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="BoxNow",
            error=str(exc),
            remedy=remedy_with_a_button(
                order_id,
                _(
                    "Fix the locker on the BoxNow shipment or the contact "
                    "details on the order, then press “Create BoxNow parcel "
                    "now” on that shipment."
                ),
            ),
        )
        # What the sweep reads before alerting about the same failure.
        BoxNowUncertainCreation.record_staff_alerted(order_id)
        return {
            "status": "boxnow_api_error",
            "order_id": order_id,
            "code": exc.code,
            "message": str(exc),
        }

    if shipment.parcel_state == BoxNowParcelState.CANCELED:
        # Canceled instead of created: the order was canceled (its cancel
        # finished here), or the shipment was: while BoxNow answered, or
        # before this dispatch ran (a delayed task, a retry; the creation
        # asked BoxNow for nothing). A no-op, with no retry and no alert:
        # staff canceled it, and the reissue resets it to PENDING_CREATION
        # before it dispatches.
        order_canceled = Order.objects.filter(
            pk=order_id, status=OrderStatus.CANCELED
        ).exists()
        logger.info(
            "BoxNow parcel for order %s not created: the %s was canceled "
            "(parcel_id=%s)",
            order_id,
            "order" if order_canceled else "shipment",
            shipment.parcel_id,
            extra={"order_id": order_id, "parcel_id": shipment.parcel_id},
        )
        return {
            "status": "order_canceled"
            if order_canceled
            else "shipment_canceled",
            "order_id": order_id,
            "parcel_id": shipment.parcel_id,
        }

    logger.info(
        "BoxNow shipment created for order %s: parcel_id=%s delivery_request_id=%s",
        order_id,
        shipment.parcel_id,
        shipment.delivery_request_id,
        extra={
            "order_id": order_id,
            "parcel_id": shipment.parcel_id,
            "delivery_request_id": shipment.delivery_request_id,
        },
    )
    return {
        "status": "ok",
        "order_id": order_id,
        "parcel_id": shipment.parcel_id,
        "delivery_request_id": shipment.delivery_request_id,
    }


@shared_task(
    bind=True,
    base=BoxNowTask,
    # LockWaitRanOut: another locker writer held the store's locker lock
    # past the statement timeout (``shipping_boxnow.locks``).
    autoretry_for=(BoxNowRetryableError, LockWaitRanOut),
    retry_backoff=True,
    retry_backoff_max=3600,
    max_retries=3,
)
def sync_boxnow_lockers(self) -> dict[str, int]:
    """Refresh the local BoxNowLocker cache from BoxNow's destinations API.

    Scheduled daily via Celery beat (see settings.CELERY_BEAT_SCHEDULE key
    ``sync-boxnow-lockers``). Upserts rows by external_id and marks any
    locker absent from the latest response as is_active=False.
    """
    if _skip_if_boxnow_unconfigured("sync_boxnow_lockers"):
        return {
            "created": 0,
            "updated": 0,
            "deactivated": 0,
            "skipped_no_country": 0,
        }

    result = BoxNowLockers.sync_lockers()
    # ``extra=result`` would crash because ``result['created']`` collides with
    # ``LogRecord.created`` (built-in timestamp attribute, raises KeyError in
    # ``Logger.makeRecord``). Namespace the counters under a wrapper key.
    logger.info(
        "BoxNow locker sync complete: %s",
        result,
        extra={"counters": result},
    )
    return result


@shared_task
def sync_boxnow_locker_catalogue() -> list[dict[str, str]]:
    """BOX NOW's public locker catalogue is one file for every store: fetch
    it once here, in the public schema, and have each store with BOX NOW on
    apply it (``apply_boxnow_locker_catalogue``). Scheduled hourly
    (``sync-boxnow-locker-catalogue``): availability moves during the day
    and the files are static and small."""
    catalogue = boxnow_catalogue.fetch_catalogues()
    if not catalogue:
        return []
    return run_for_all_tenants(
        "shipping_boxnow.tasks.apply_boxnow_locker_catalogue",
        catalogue=catalogue,
    )


@shared_task(
    base=BoxNowTask,
    # Another locker writer held the store's locker lock past the
    # statement timeout (``shipping_boxnow.locks``); the next hourly run
    # would apply a newer catalogue, so a few quick tries are enough.
    autoretry_for=(LockWaitRanOut,),
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=3,
)
def apply_boxnow_locker_catalogue(
    catalogue: dict[str, dict[str, list]],
) -> dict[str, int]:
    """Set this store's locker sizes and availability from the public
    catalogue the fan-out fetched once for every store
    (``shipping_boxnow.catalogue``). A store without BOX NOW is skipped."""
    if _skip_if_boxnow_unconfigured("apply_boxnow_locker_catalogue"):
        return {"updated": 0, "unknown": 0}

    return boxnow_catalogue.apply_catalogues(catalogue, keep=True)


@shared_task(
    bind=True,
    base=BoxNowTask,
    autoretry_for=(BoxNowRetryableError,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def process_boxnow_webhook_event(
    self, envelope: dict[str, Any]
) -> dict[str, Any]:
    """Apply a verified BoxNow webhook envelope asynchronously.

    The HTTP view verifies the HMAC signature synchronously, then
    dispatches the actual state-machine work here so the request
    returns 200 to BoxNow within milliseconds even if the apply path
    needs to chase Celery sub-tasks (arrival emails, order-status
    transitions, etc.). This eliminates web worker saturation
    during BoxNow retry storms.
    """
    try:
        event = BoxNowTracking.apply_webhook_event(envelope)
    except BoxNowRetryableError:
        # Surface to the autoretry decorator above.
        raise
    except Exception as exc:  # pragma: no cover — defensive
        # The HTTP view already returned 200, so BoxNow will not retry —
        # a malformed/unexpected payload here means the event is lost
        # (a possibly-missed state transition). Page admins instead of
        # dropping it on a log line nobody reads (same rationale as the
        # shipment-creation alert; cf. prod order 143).
        message_id = str(envelope.get("id", "<unknown>"))
        logger.exception(
            "BoxNow webhook apply failed for message %s",
            message_id,
        )
        shipping_alerts.alert_admins_webhook_processing_failed(
            carrier="BoxNow", message_id=message_id, error=str(exc)
        )
        return {
            "status": "error",
            "message_id": envelope.get("id", ""),
            "error": str(exc),
        }

    return {
        "status": "ok",
        "message_id": envelope.get("id", ""),
        "parcel_event_id": getattr(event, "id", None) if event else None,
    }


@shared_task(
    bind=True,
    base=TenantTask,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=3,
)
def boxnow_send_arrival_notification(
    self, parcel_event_id: int
) -> dict[str, Any]:
    """Notify the customer that their parcel arrived at the BoxNow locker.

    Sends an email (HTML + text) and creates a Notification row (which
    fans out to the WebSocket via the existing post-save signal on
    NotificationUser). Triggered by BoxNowTracking.apply_webhook_event
    when a ``final-destination`` event is received.

    Both side-effects (email and in-app notification) are attempted; a
    failure in one does not prevent the other. On any exception Celery
    retries the whole task — both calls are idempotent enough for
    duplicate delivery to be acceptable (sending two emails in a crash
    scenario is far better than sending none).
    """
    try:
        event = BoxNowParcelEvent.objects.select_related(
            "shipment__order", "shipment__locker"
        ).get(id=parcel_event_id)
    except BoxNowParcelEvent.DoesNotExist:
        logger.error(
            "BoxNowParcelEvent %s not found — cannot send arrival notification",
            parcel_event_id,
        )
        # Non-retryable: the event row is absent (was it deleted?).
        # Return a status dict; Celery would retry needlessly on a missing
        # row.
        return {
            "status": "event_not_found",
            "parcel_event_id": parcel_event_id,
        }

    shipment = event.shipment
    order = shipment.order
    locker = shipment.locker
    locker_address = (
        locker.address_line_1
        if locker is not None
        else shipment.locker_external_id
    )

    # --- Email -----------------------------------------------------------
    email_sent = email_send.was_sent(
        email_send.send_email("shipping.boxnow_at_locker", shipment)
    )
    if email_sent:
        logger.info(
            "BoxNow arrival notification email sent for order %s (parcel=%s)",
            order.id,
            shipment.parcel_id,
            extra={"order_id": order.id, "parcel_id": shipment.parcel_id},
        )

    # --- In-app notification (WebSocket fan-out) -------------------------
    # Only possible when the order is linked to a registered user.
    if order.user_id:
        translations: dict[str, dict[str, str]] = {
            "el": {
                "title": "Το πακέτο σας έφτασε!",
                "message": (
                    f"Voucher: {shipment.parcel_id}. Locker: {locker_address}"
                ),
            },
        }
        create_user_notification(
            user=order.user,
            translations=translations,
            kind=NotificationKindEnum.SUCCESS,
            category=NotificationCategoryEnum.SHIPPING,
            priority=NotificationPriorityEnum.HIGH,
            notification_type=NotificationTypeEnum.BOXNOW_PARCEL_AT_LOCKER,
            link=account_order_path(order),
        )

    return {
        "status": "sent" if email_sent else "email_not_sent",
        "order_id": order.id,
        "parcel_id": shipment.parcel_id,
    }


# ---------------------------------------------------------------------------
# Poll-based reconciliation tasks (defence-in-depth against missed webhooks).
# ---------------------------------------------------------------------------

# Cluster-wide single-flight mutex for the batch dispatcher. Multiple
# beat consumers must not each dispatch the full fan-out; ``cache.add``
# on Redis is atomic (SET NX + TTL).
_BOXNOW_POLL_BATCH_LOCK_KEY = "boxnow:poll_batch:lock"
_BOXNOW_POLL_BATCH_LOCK_TTL = 13 * 60  # 13 minutes — beat fires every 15.

# Sub-task dispatch stagger. BoxNow does not publish a hard request
# rate limit, but 5 req/sec is a polite default that matches the ACS
# poll pattern (which has been running cleanly).
_BOXNOW_POLL_DISPATCH_STAGGER_SECONDS = 0.2


@shared_task(
    bind=True,
    base=BoxNowTask,
    autoretry_for=(BoxNowRetryableError,),
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=3,
)
def poll_boxnow_tracking_batch(
    self, *, max_per_run: int = 200
) -> dict[str, Any]:
    """Dispatch one ``poll_boxnow_tracking_one`` task per active shipment.

    Beat-scheduled to run every 15 minutes. Sub-tasks fan out with a
    fixed dispatch stagger so even a 200-shipment fan-out is paced
    well within any reasonable rate budget. A Redis-backed mutex
    keeps the dispatch single-flight across worker pods (the same
    pattern the ACS batch poll uses).
    """
    if _skip_if_boxnow_unconfigured("poll_boxnow_tracking_batch"):
        return {"dispatched": 0, "skipped": True}

    # BoxNow asked this store to wait (a 429): sub-tasks already sent
    # cannot be recalled, so none is sent until the wait is over.
    if boxnow_client.BoxNowClient.rate_limited_for() is not None:
        return {"dispatched": 0, "rate_limited": True}

    if not django_cache.cache.add(
        _BOXNOW_POLL_BATCH_LOCK_KEY, 1, _BOXNOW_POLL_BATCH_LOCK_TTL
    ):
        logger.info(
            "poll_boxnow_tracking_batch: another worker holds the lock "
            "— skipping this tick"
        )
        return {"dispatched": 0, "skipped": True}

    try:
        now = timezone.now()
        due = Q(last_polled_at__isnull=True) | Q(
            last_polled_at__lt=now - timedelta(minutes=15)
        )
        # An expired parcel is on its way back to the store, and only its
        # "returned" event says when it gets there. Asked now and then, for
        # a bounded time, so a lost webhook does not hide it.
        coming_back = Q(
            parcel_state=BoxNowParcelState.EXPIRED,
            last_event_at__gte=now
            - timedelta(days=settings.RETURNED_PARCEL_WATCH_DAYS),
        ) & (
            Q(last_polled_at__isnull=True)
            | Q(
                last_polled_at__lt=now
                - timedelta(hours=settings.RETURNING_PARCEL_POLL_HOURS)
            )
        )
        candidates = list(
            BoxNowShipment.objects.real()
            .filter(parcel_id__isnull=False)
            .exclude(
                parcel_state__in=[
                    BoxNowParcelState.PENDING_CREATION,
                    BoxNowParcelState.DELIVERED,
                    BoxNowParcelState.RETURNED,
                    BoxNowParcelState.CANCELED,
                    BoxNowParcelState.LOST,
                    BoxNowParcelState.MISSING,
                ]
            )
            .filter(
                (due & ~Q(parcel_state=BoxNowParcelState.EXPIRED)) | coming_back
            )
            .order_by("last_polled_at")
            .values_list("id", flat=True)[:max_per_run]
        )

        for index, shipment_id in enumerate(candidates):
            poll_boxnow_tracking_one.apply_async(
                args=[shipment_id],
                countdown=index * _BOXNOW_POLL_DISPATCH_STAGGER_SECONDS,
            )
        return {"dispatched": len(candidates)}
    finally:
        django_cache.cache.delete(_BOXNOW_POLL_BATCH_LOCK_KEY)


@shared_task(
    bind=True,
    base=BoxNowTask,
    autoretry_for=(BoxNowRetryableError, ConnectionError),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
)
def poll_boxnow_tracking_one(self, shipment_id: int) -> dict[str, Any]:
    """Poll one BoxNowShipment and apply any new state transitions.

    While BoxNow rate-limits the store (a 429, ``Retry-After``), a poll
    already dispatched makes no call: the next batch polls it again.
    """
    if boxnow_client.BoxNowClient.rate_limited_for() is not None:
        return {"status": "rate_limited", "shipment_id": shipment_id}

    try:
        shipment = BoxNowShipment.objects.select_related("order").get(
            id=shipment_id
        )
    except BoxNowShipment.DoesNotExist:
        return {"status": "not_found", "shipment_id": shipment_id}

    try:
        result = BoxNowTracking.sync_shipment_state(shipment)
    except BoxNowRetryableError:
        # Transient — re-raise so autoretry_for retries rather than the
        # handler below swallowing it as a permanent poll failure.
        raise
    except BoxNowAPIError as exc:
        logger.warning(
            "BoxNow poll failed for shipment=%s: %s", shipment_id, exc
        )
        return {
            "status": "boxnow_api_error",
            "shipment_id": shipment_id,
            "message": str(exc),
        }

    return {
        "status": "ok",
        "shipment_id": shipment_id,
        **result,
    }


@shared_task(base=TenantTask)
def purge_expired_boxnow_parcel_events() -> dict[str, int]:
    """Delete parcel events of settled shipments past the retention period.

    ``CARRIER_TRACKING_EVENT_RETENTION_DAYS`` counts from the day the event
    was recorded; only a shipment in a terminal state loses events, the
    tracking poll still reads one in flight.
    """
    cutoff = timezone.now() - timedelta(
        days=settings.CARRIER_TRACKING_EVENT_RETENTION_DAYS
    )
    deleted = delete_in_batches(
        BoxNowParcelEvent.objects.filter(
            shipment__parcel_state__in=TERMINAL_STATES,
            created_at__lt=cutoff,
        )
    )
    if deleted:
        logger.info(
            "Purged %s BoxNow parcel events of settled shipments", deleted
        )
    return {"deleted": deleted}


@shared_task(base=TenantTask)
def settle_uncertain_boxnow_creations(
    *, max_per_run: int = 100
) -> dict[str, int]:
    """Settle the creations whose outcome stayed uncertain past the settle
    time (#712): ``BoxNowUncertainCreation.settle_uncertain_creation`` per shipment.

    Beat-scheduled through ``tenant.tasks.fanout_settle_uncertain_boxnow_
    creations``. A shipment BoxNow did not answer for is counted and left
    for the next run, so one failure never stops the rest.
    """
    if _skip_if_boxnow_unconfigured("settle_uncertain_boxnow_creations"):
        return {}

    if boxnow_client.BoxNowClient.rate_limited_for() is not None:
        return {"rate_limited": 1}

    candidates = list(
        BoxNowShipment.objects.real()
        .filter(
            parcel_id__isnull=True,
            metadata__has_key="creation_uncertain_at",
        )
        .exclude(metadata__creation_uncertain_at=None)
        .exclude(parcel_state=BoxNowParcelState.CANCELED)
        .order_by("updated_at")
        .values_list("id", flat=True)[:max_per_run]
    )
    outcomes: Counter[str] = Counter()
    for shipment_id in candidates:
        try:
            outcomes[
                BoxNowUncertainCreation.settle_uncertain_creation(shipment_id)
            ] += 1
        except BoxNowAuthError as exc:
            # The store's credentials: every other shipment would fail the
            # same way. They keep their stamps and settle once BoxNow
            # accepts the credentials; staff are told once.
            order_id = (
                BoxNowShipment.objects.filter(pk=shipment_id)
                .values_list("order_id", flat=True)
                .get()
            )
            BoxNowUncertainCreation.alert_credentials_refused(
                order_id, exc, waiting=len(candidates)
            )
            outcomes["credentials_refused"] += 1
            break
        except BoxNowRetryableError as exc:
            if exc.status_code != 429:
                logger.warning(
                    "settle_uncertain_boxnow_creations: shipment=%s not "
                    "settled, BoxNow did not answer: %s",
                    shipment_id,
                    exc,
                )
                outcomes["unanswered"] += 1
                continue
            # A rate limit: every further call would be refused too. The
            # rest wait for the next run, after BoxNow's Retry-After.
            outcomes["rate_limited"] += 1
            break
        except BoxNowAPIError as exc:
            logger.warning(
                "settle_uncertain_boxnow_creations: shipment=%s not "
                "settled, BoxNow did not answer: %s",
                shipment_id,
                exc,
            )
            outcomes["unanswered"] += 1
    return dict(outcomes)


# ---------------------------------------------------------------------------
# Fan-outs: beat runs each in the public schema, and it queues the task in
# every store's. Each keeps the name it had in ``tenant.tasks``, by which
# beat, queued messages and deferred dispatches address it.
# ---------------------------------------------------------------------------


@shared_task(
    base=TenantTask, name="tenant.tasks.fanout_poll_boxnow_tracking_batch"
)
def fanout_poll_boxnow_tracking_batch():
    return run_for_all_tenants(
        "shipping_boxnow.tasks.poll_boxnow_tracking_batch"
    )


@shared_task(
    base=TenantTask,
    name="tenant.tasks.fanout_settle_uncertain_boxnow_creations",
)
def fanout_settle_uncertain_boxnow_creations():
    # Suspended stores too: a canceled order's parcel may be live at
    # BoxNow whatever the store's status.
    return run_for_all_tenants(
        "shipping_boxnow.tasks.settle_uncertain_boxnow_creations",
        include_suspended=True,
    )


@shared_task(base=TenantTask, name="tenant.tasks.fanout_sync_boxnow_lockers")
def fanout_sync_boxnow_lockers():
    return run_for_all_tenants("shipping_boxnow.tasks.sync_boxnow_lockers")


@shared_task(
    base=TenantTask,
    name="tenant.tasks.fanout_purge_expired_boxnow_parcel_events",
)
def fanout_purge_expired_boxnow_parcel_events():
    return run_for_all_tenants(
        "shipping_boxnow.tasks.purge_expired_boxnow_parcel_events",
        include_suspended=True,
    )
