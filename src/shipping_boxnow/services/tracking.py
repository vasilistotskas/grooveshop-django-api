"""BoxNow's parcel events (webhook and poll) applied to shipment and order."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from notification.enum import (
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationPriorityEnum,
    NotificationTypeEnum,
)
from notification.services import create_user_notification
from order.exceptions import InvalidStatusTransitionError
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.payments.offline_settlement import OfflineSettlementService
from order.signals import order_paid, order_parcel_returned
from order.storefront_links import account_order_path
from shipping.locks import lock_with_order
from shipping_boxnow import client as boxnow_client
from shipping_boxnow.enum import (
    BoxNowParcelState,
    BoxNowPaymentMode,
)
from shipping_boxnow.models import (
    BoxNowParcelEvent,
    BoxNowShipment,
)
from tenant import celery as tenant_celery
lazy from shipping_boxnow import tasks as boxnow_tasks

logger = logging.getLogger(__name__)


#: ``Order.payment_method`` of an order BoxNow collected cash for, and the
#: provider of its payment-ledger row.
_COD_PAYMENT_METHOD = "boxnow_cod"


# BoxNow webhook events that should advance the Order to SHIPPED.
# Only applied when the order has not yet reached SHIPPED / a later state.
_SHIPPED_EVENTS: frozenset[str] = frozenset(
    {
        BoxNowParcelState.FINAL_DESTINATION,
        BoxNowParcelState.ACCEPTED_TO_LOCKER,
    }
)


# Order statuses that are "earlier" than SHIPPED — the only ones from which
# we are allowed to advance forward to SHIPPED.
_PRE_SHIPPED_STATUSES: frozenset[str] = frozenset({"PENDING", "PROCESSING"})


# Terminal Order statuses — never move backwards from these.
_TERMINAL_ORDER_STATUSES: frozenset[str] = frozenset(
    {"DELIVERED", "COMPLETED", "CANCELED", "RETURNED", "REFUNDED"}
)


class BoxNowTracking:
    """BoxNow's parcel events (webhook and poll) applied to shipment and order."""

    @classmethod
    def apply_webhook_event(cls, envelope: dict) -> BoxNowParcelEvent | None:
        """
        Process a verified BoxNow CloudEvents webhook envelope.

        Why this method is not itself decorated with @transaction.atomic
        ----------------------------------------------------------------
        The outer idempotency check (``BoxNowParcelEvent`` already exists)
        must be visible to all DB connections before we enter the inner
        atomic block.  Wrapping everything in a single outer transaction
        would cause the idempotency SELECT to read uncommitted state from
        a concurrent call in the same outer transaction.  Instead the
        inner ``transaction.atomic()`` context manager handles
        consistency for the state-changing work only.

        Idempotency
        -----------
        ``webhook_message_id`` maps to the CloudEvents ``id`` field and
        is a unique DB column.  If a record for that ID already exists
        we return ``None`` immediately — BoxNow will receive a 200 OK so
        it stops retrying.

        Out-of-order delivery
        ---------------------
        BoxNow's retry mechanism can deliver events out of chronological
        order.  We only update ``shipment.parcel_state`` when the event's
        ``event_time`` is newer than ``shipment.last_event_at``, so a
        late-arriving ``in-depot`` event never overwrites an already
        applied ``delivered`` state.

        Args:
            envelope: The full parsed webhook JSON body.

        Returns:
            The created ``BoxNowParcelEvent``, or ``None`` if the event
            was already processed (idempotent no-op).
        """
        data: dict = envelope["data"]
        message_id: str = envelope["id"]
        # SHA-256 of the HMAC-signed ``data`` bytes, stamped by the webhook
        # view. Absent only for events queued before this field shipped;
        # "" rather than None so the stored column has one spelling for
        # "no fingerprint" — every use below already tests it for truth.
        data_fingerprint: str = envelope.get("_data_fingerprint") or ""

        # --- Replay window -------------------------------------------------
        # ``data.time`` is inside the HMAC-signed bytes, so an old event
        # cannot be re-dated. The dedup rows below are kept for
        # ``CARRIER_TRACKING_EVENT_RETENTION_DAYS``, far longer than this
        # window (``settings`` refuses the reverse), so every event the
        # window admits still meets its own row, and one it refuses never
        # needed the row.
        signed_time = parse_datetime(data["time"])
        max_age = timedelta(days=settings.BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS)
        if signed_time is not None and signed_time < timezone.now() - max_age:
            logger.warning(
                "apply_webhook_event: event older than %s days — ignoring "
                "(message_id=%s, time=%s)",
                settings.BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS,
                message_id,
                data["time"],
            )
            return None

        # --- Idempotency check (outside transaction) ----------------------
        # Dedup on the message id (BoxNow retries reuse it) AND on the
        # signed-content fingerprint (a replay under a forged/new id keeps
        # the same signed ``data``, so it collides here even though the id
        # differs).
        dedup = Q(webhook_message_id=message_id)
        if data_fingerprint:
            dedup |= Q(data_fingerprint=data_fingerprint)
        if BoxNowParcelEvent.objects.filter(dedup).exists():
            logger.info(
                "apply_webhook_event: already processed — skipping "
                "(message_id=%s, data_fingerprint=%s)",
                message_id,
                (data_fingerprint or "<none>")[:12],
            )
            return None

        # --- Pre-check shipment exists (no lock — autocommit) ----------
        parcel_id: str = data["parcelId"]
        if not BoxNowShipment.objects.filter(parcel_id=parcel_id).exists():
            # BoxNow may fire hooks before we have finished persisting
            # the shipment row (race between create_shipment_for_order
            # task and the first incoming hook).  Log and return — the
            # webhook view will still return 200 OK.
            logger.warning(
                "apply_webhook_event: no BoxNowShipment found for "
                "parcel_id=%s (message_id=%s) — ignoring",
                parcel_id,
                message_id,
            )
            return None

        # --- Map webhook event to our enum -------------------------------
        # `event_type` is a CharField so it accepts either an enum
        # member's `.value` (the canonical case) or the raw webhook
        # string when BoxNow ships a state we haven't mapped yet —
        # narrow to `str` either way and store that.
        raw_event: str = data["event"]
        mapped_state: str
        try:
            mapped_state = BoxNowParcelState.from_webhook_event(raw_event)
        except ValueError:
            logger.warning(
                "apply_webhook_event: unknown BoxNow event %r for "
                "parcel_id=%s — storing as-is and continuing",
                raw_event,
                parcel_id,
            )
            mapped_state = raw_event

        # --- Parse event timestamp ---------------------------------------
        event_time = signed_time

        # --- Atomic block: lock shipment + create event + update order ---
        # ``select_for_update`` MUST live inside ``transaction.atomic``
        # — outside, under autocommit, the lock is released the instant
        # the SELECT statement completes (silent no-op). The previous
        # code took the lock outside the block and then read the stale
        # ``shipment`` reference inside, leaving the state-update path
        # racy under two concurrent webhooks for the same parcel.
        with transaction.atomic():
            try:
                shipment: BoxNowShipment = lock_with_order(
                    BoxNowShipment.objects.filter(parcel_id=parcel_id)
                )
            except BoxNowShipment.DoesNotExist:
                # Disappeared between the pre-check and the lock — same
                # outcome: skip and let BoxNow retry the webhook.
                logger.warning(
                    "apply_webhook_event: BoxNowShipment for parcel_id=%s "
                    "vanished between pre-check and lock (message_id=%s)",
                    parcel_id,
                    message_id,
                )
                return None

            # Re-check idempotency inside the lock. The ``select_for_update``
            # on the shipment above serialises concurrent webhooks for THIS
            # parcel, so a racing duplicate blocks here and then sees the
            # row. A replay under a fresh id carries a matching
            # ``data_fingerprint`` but a NEW ``message_id`` — which the
            # message_id-keyed ``get_or_create`` below would not catch — so
            # guard the fingerprint explicitly.
            if (
                data_fingerprint
                and BoxNowParcelEvent.objects.filter(
                    data_fingerprint=data_fingerprint
                ).exists()
            ):
                logger.warning(
                    "apply_webhook_event: replay detected — "
                    "data_fingerprint=%s already processed under a "
                    "different message_id (incoming id=%s) — skipping",
                    data_fingerprint[:12],
                    message_id,
                )
                return None

            # Re-check idempotency inside the transaction in case a
            # concurrent request inserted the row after our outer check.
            event, created = BoxNowParcelEvent.objects.get_or_create(
                webhook_message_id=message_id,
                defaults={
                    "shipment": shipment,
                    "data_fingerprint": data_fingerprint,
                    "event_type": mapped_state,
                    "parcel_state": data.get("parcelState", ""),
                    "event_time": event_time,
                    "display_name": (
                        data.get("eventLocation", {}).get("displayName", "")
                    ),
                    "postal_code": (
                        data.get("eventLocation", {}).get("postalCode", "")
                    ),
                    "additional_information": data.get(
                        "additionalInformation", ""
                    ),
                    "raw_payload": envelope,
                },
            )

            if not created:
                # Race: another worker beat us here between the outer
                # check and the get_or_create call.
                logger.info(
                    "apply_webhook_event: message_id=%s inserted by "
                    "concurrent worker — no-op",
                    message_id,
                )
                return None

            # --- Update shipment state (out-of-order protection) ---------
            if shipment.last_event_at is None or (
                event_time is not None and event_time > shipment.last_event_at
            ):
                shipment.parcel_state = mapped_state
                shipment.last_event_at = event_time
                shipment.save(
                    update_fields=[
                        "parcel_state",
                        "last_event_at",
                        "updated_at",
                    ]
                )
                logger.info(
                    "apply_webhook_event: parcel_id=%s state → %s "
                    "(event_time=%s)",
                    parcel_id,
                    mapped_state,
                    event_time,
                )
            else:
                logger.info(
                    "apply_webhook_event: parcel_id=%s out-of-order "
                    "event %r (event_time=%s ≤ last_event_at=%s) — "
                    "shipment state NOT updated",
                    parcel_id,
                    raw_event,
                    event_time,
                    shipment.last_event_at,
                )

            # --- Map BoxNow event to Order status transition --------------
            cls._apply_order_status_transition(shipment, mapped_state)
            cls._announce_return(shipment, mapped_state)

            # --- Enqueue arrival notification for final-destination -------
            # Wrap ``.delay`` in ``transaction.on_commit`` so the Celery
            # worker only sees the BoxNowParcelEvent row AFTER this
            # atomic block commits. Without the wrapper the worker can
            # dequeue before commit and crash on ``DoesNotExist`` (same
            # class of bug as ACS order 47 — see project memory
            # ``project_shipping_dispatch_on_commit``).
            if mapped_state == BoxNowParcelState.FINAL_DESTINATION:
                # Deferred to on_commit — we're inside ``transaction.atomic``
                # and Celery dispatched mid-transaction can deliver to a
                # worker that races the COMMIT, causing
                # ``BoxNowParcelEvent.DoesNotExist``. The schema is stamped
                # at registration for the same reason it is everywhere
                # else: this webhook loops over tenants, so by the time the
                # hook fires the connection may be on another one.
                tenant_celery.dispatch_on_commit(
                    boxnow_tasks.boxnow_send_arrival_notification, [event.id]
                )

            # --- Inline WebSocket notification on parcel delivery ---------
            # No email here — the customer already gets order-status emails
            # from the order app. This single Notification row + its post-save
            # signal fan-out is enough for the BOXNOW_PARCEL_DELIVERED toast
            # the Nuxt websocket plugin wires up.
            elif mapped_state == BoxNowParcelState.DELIVERED:
                cls._dispatch_delivered_notification(shipment)

        return event

    @staticmethod
    def _dispatch_delivered_notification(shipment: BoxNowShipment) -> None:
        """Create a BOXNOW_PARCEL_DELIVERED in-app notification.

        Fast-path inline dispatch (no Celery task) since this only writes
        a single row and the post-save signal handles the WebSocket fan-out.
        Failures are logged but never propagate — the webhook signature was
        already verified, so we always want to return 200 to BoxNow.
        """
        order = shipment.order
        if not order.user_id:
            # Guest order — no in-app notification target.
            return

        try:
            translations = {
                "el": {
                    "title": "Το πακέτο παραλήφθηκε",
                    "message": (
                        "Παραλάβατε το πακέτο σας από το BOX NOW locker"
                    ),
                },
            }
            create_user_notification(
                user=order.user,
                translations=translations,
                kind=NotificationKindEnum.SUCCESS,
                category=NotificationCategoryEnum.SHIPPING,
                priority=NotificationPriorityEnum.NORMAL,
                notification_type=NotificationTypeEnum.BOXNOW_PARCEL_DELIVERED,
                link=account_order_path(order),
            )
        except Exception:
            logger.exception(
                "BoxNow delivered notification failed for order %s "
                "(parcel=%s) — webhook still returns 200",
                order.id,
                shipment.parcel_id,
            )

    # Synthetic message-id prefix for events recorded via the REST poll
    # path instead of a CloudEvents webhook delivery. Stays compatible
    # with the unique-key idempotency contract on
    # ``BoxNowParcelEvent.webhook_message_id`` while making the source
    # of each row traceable in audits.
    _POLL_MESSAGE_ID_PREFIX = "poll"

    @classmethod
    def sync_shipment_state(cls, shipment: BoxNowShipment) -> dict[str, Any]:
        """Reconcile one shipment with the BoxNow REST API.

        Why this exists
        ---------------
        BoxNow's webhook URL is **partner-managed on BoxNow's side**
        (per Webhook-Based Parcel Tracking Guide v1.4 §"Hook
        Management": _"BOX NOW will assist partners in configuring
        their webhook to the appropriate URL"_). There is no
        self-serve registration. If their support hasn't wired our
        URL yet — or a single delivery is silently dropped — the
        webhook path goes dark and parcel state freezes at whatever
        we last observed (e.g. ``new`` after creation). A 15-minute
        poll converges state independent of webhook health.

        How it stays consistent with the webhook path
        ---------------------------------------------
        * Each event row inserted carries a deterministic synthetic
          ``webhook_message_id`` of the form
          ``poll:{parcel_id}:{event_type}:{event_time_iso}``. The
          unique constraint on the column means a re-poll of the
          same parcel is idempotent — duplicates collapse silently.
        * Before inserting we also check for an event matching
          ``(shipment, event_type, event_time)`` so that a real
          webhook event that landed first (with BoxNow's own message
          id) is never duplicated by the poll.
        * State updates honour the same out-of-order protection as
          ``apply_webhook_event``: ``shipment.parcel_state`` only
          moves forward when the new event's ``event_time`` is
          strictly greater than ``shipment.last_event_at``.
        * Downstream side-effects mirror the webhook path: order
          status cascades via ``_apply_order_status_transition``,
          locker-arrival notification on
          ``final-destination``, delivered notification on
          ``delivered``.

        Returns:
            ``{"parcel_id", "events_synced", "state", "last_event_at"}``
        """
        if not shipment.parcel_id:
            logger.warning(
                "sync_shipment_state: shipment %s has no parcel_id — "
                "cannot poll",
                shipment.pk,
            )
            return {
                "parcel_id": None,
                "events_synced": 0,
                "state": shipment.parcel_state,
                "last_event_at": shipment.last_event_at,
            }

        parcel_id = shipment.parcel_id
        logger.info(
            "sync_shipment_state: polling BoxNow for parcel_id=%s",
            parcel_id,
        )

        # ``paymentMode`` has "Default value: prepaid" (API Manual v7.2,
        # §6.5.3; partner-api-1.68.yaml, ``PaymentMode``), which would
        # filter a cash-on-delivery parcel out of a call naming none, so
        # the parcel is asked for in the mode it was created with (#691).
        response = boxnow_client.BoxNowClient().get_parcel_info(
            parcel_id=parcel_id, payment_mode=shipment.payment_mode
        )
        data_rows: list[dict] = (response or {}).get("data") or []
        if not data_rows:
            logger.warning(
                "sync_shipment_state: BoxNow returned no data for "
                "parcel_id=%s — likely not yet visible or wrong id",
                parcel_id,
            )
            # Still bump last_polled_at so the batch task can move on
            # to next candidates rather than spinning on this one.
            BoxNowShipment.objects.filter(pk=shipment.pk).update(
                last_polled_at=timezone.now()
            )
            return {
                "parcel_id": parcel_id,
                "events_synced": 0,
                "state": shipment.parcel_state,
                "last_event_at": shipment.last_event_at,
            }

        parcel = data_rows[0]
        events: list[dict] = parcel.get("events") or []
        events_synced = 0

        # Apply events in chronological order so the state machine
        # observes transitions the same way the webhook stream would
        # have delivered them (oldest first).
        for event in sorted(events, key=lambda e: e.get("createTime") or ""):
            applied = cls._apply_poll_event(shipment, parcel, event)
            if applied is not None:
                events_synced += 1

        BoxNowShipment.objects.filter(pk=shipment.pk).update(
            last_polled_at=timezone.now()
        )
        shipment.refresh_from_db(
            fields=["parcel_state", "last_event_at", "last_polled_at"]
        )

        logger.info(
            "sync_shipment_state: parcel_id=%s events_synced=%d state=%s",
            parcel_id,
            events_synced,
            shipment.parcel_state,
        )

        return {
            "parcel_id": parcel_id,
            "events_synced": events_synced,
            "state": shipment.parcel_state,
            "last_event_at": shipment.last_event_at,
        }

    @classmethod
    def _apply_poll_event(
        cls,
        shipment: BoxNowShipment,
        parcel: dict,
        event: dict,
    ) -> BoxNowParcelEvent | None:
        """Idempotently insert one poll-derived event and cascade state.

        Returns the new ``BoxNowParcelEvent`` row, or ``None`` if the
        event was already recorded (via webhook or a prior poll).
        """
        raw_event = event.get("type") or ""
        event_time_raw = event.get("createTime")
        if not raw_event or not event_time_raw:
            logger.warning(
                "_apply_poll_event: malformed event for parcel_id=%s — %r",
                shipment.parcel_id,
                event,
            )
            return None

        try:
            mapped_state = BoxNowParcelState.from_webhook_event(raw_event)
        except ValueError:
            logger.warning(
                "_apply_poll_event: unknown BoxNow event %r for "
                "parcel_id=%s — recording as-is",
                raw_event,
                shipment.parcel_id,
            )
            mapped_state = raw_event

        event_time = parse_datetime(event_time_raw)

        with transaction.atomic():
            locked = lock_with_order(
                BoxNowShipment.objects.filter(pk=shipment.pk)
            )

            # Two-stage dedup so the poll never duplicates a webhook
            # row that arrived with BoxNow's own CloudEvents id.
            already_recorded = BoxNowParcelEvent.objects.filter(
                shipment=locked,
                event_type=mapped_state,
                event_time=event_time,
            ).exists()
            if already_recorded:
                return None

            synthetic_id = (
                f"{cls._POLL_MESSAGE_ID_PREFIX}:{locked.parcel_id}:"
                f"{mapped_state}:{event_time_raw}"
            )

            new_event, created = BoxNowParcelEvent.objects.get_or_create(
                webhook_message_id=synthetic_id,
                defaults={
                    "shipment": locked,
                    "event_type": mapped_state,
                    "parcel_state": parcel.get("state", ""),
                    "event_time": event_time,
                    "display_name": event.get("locationDisplayName", "") or "",
                    "postal_code": event.get("postalCode", "") or "",
                    "additional_information": "",
                    "raw_payload": {
                        "source": "poll",
                        "event": event,
                        "parcel_summary": {
                            "id": parcel.get("id"),
                            "state": parcel.get("state"),
                            "updateTime": parcel.get("updateTime"),
                        },
                    },
                },
            )

            if not created:
                # Lost a race with a concurrent poll that won the
                # unique-key insert microseconds earlier.
                return None

            if locked.last_event_at is None or (
                event_time is not None and event_time > locked.last_event_at
            ):
                locked.parcel_state = mapped_state
                locked.last_event_at = event_time
                locked.save(
                    update_fields=[
                        "parcel_state",
                        "last_event_at",
                        "updated_at",
                    ]
                )

            cls._apply_order_status_transition(locked, mapped_state)
            cls._announce_return(locked, mapped_state)

            if mapped_state == BoxNowParcelState.FINAL_DESTINATION:
                tenant_celery.dispatch_on_commit(
                    boxnow_tasks.boxnow_send_arrival_notification,
                    [new_event.id],
                )
            elif mapped_state == BoxNowParcelState.DELIVERED:
                cls._dispatch_delivered_notification(locked)

        return new_event

    @staticmethod
    def _announce_return(
        shipment: BoxNowShipment, mapped_state: BoxNowParcelState | str
    ) -> None:
        """Say that the store has the undelivered parcel again. Apart from
        the order's status, which is RETURNED since the parcel expired, days
        before BOX NOW brings it back."""
        if mapped_state == BoxNowParcelState.RETURNED:
            order_parcel_returned.send(sender=Order, order=shipment.order)

    @classmethod
    def _apply_order_status_transition(
        cls,
        shipment: BoxNowShipment,
        mapped_state: BoxNowParcelState | str,
    ) -> None:
        """
        Advance the Order's status based on the BoxNow parcel event.

        Uses ``OrderLifecycleService.update_order_status`` so signals and history
        logging fire correctly.  Swallows ``InvalidStatusTransitionError``
        with a warning so that an out-of-order or duplicate webhook event
        cannot roll back the already-recorded ``BoxNowParcelEvent``.

        A ``canceled`` parcel moves no order. BoxNow defines it as
        "Parcel has been canceled by the sender" (Webhook Tracking Guide
        v1.4.6, p. 2; API Manual v7.2, §6.5.3), and the sender is the
        store: a cancel of the order already ran ``cancel_order``, and a
        parcel canceled while the order is open was canceled on purpose
        (a wrong locker, a re-issue). The shipment is recorded CANCELED
        by the caller, and the open order behind it needs follow-up
        (``order.lifecycle.follow_up``) until staff re-issue the parcel or cancel
        the order.

        Safety rules:
        - Never move a terminal order (DELIVERED, COMPLETED, CANCELED,
          RETURNED, REFUNDED) backwards.
        - Only advance to SHIPPED if the order is still PENDING or
          PROCESSING.
        - Only advance to DELIVERED/RETURNED from non-terminal
          states (or states before the target).

        Args:
            shipment:     The ``BoxNowShipment`` whose parcel event fired
                          (must have ``order`` loaded/loadable).
            mapped_state: The ``BoxNowParcelState`` (or raw string for
                          unknown events).
        """
        order: Order = shipment.order
        current_status: str = order.status

        # Never touch a terminal order.
        if current_status in _TERMINAL_ORDER_STATUSES:
            logger.info(
                "_apply_order_status_transition: order=%s already in "
                "terminal state %r — skipping",
                order.id,
                current_status,
            )
            return

        new_status: str | None = None

        if mapped_state in _SHIPPED_EVENTS:
            # final-destination / accepted-to-locker → SHIPPED
            if current_status in _PRE_SHIPPED_STATUSES:
                new_status = "SHIPPED"

        elif mapped_state == BoxNowParcelState.DELIVERED:
            new_status = "DELIVERED"

        elif mapped_state in (
            BoxNowParcelState.RETURNED,
            BoxNowParcelState.EXPIRED,
            BoxNowParcelState.MISSING,
            BoxNowParcelState.LOST,
            BoxNowParcelState.ACCEPTED_FOR_RETURN,
        ):
            new_status = "RETURNED"

        elif mapped_state == BoxNowParcelState.CANCELED:
            # Never the order's status (see the docstring).
            logger.info(
                "BoxNow: parcel canceled for order=%s in status %r — the "
                "order is left as it is",
                order.id,
                current_status,
            )
            return

        # new / in-depot / pending-creation events → no order status change.

        if new_status is None or new_status == current_status:
            return

        # BoxNow can deliver a parcel between two polls / webhook
        # deliveries without us ever observing an intermediate
        # final_destination event (especially if the customer picks
        # up immediately). The order state machine requires
        # PROCESSING → SHIPPED → DELIVERED, so a direct jump is
        # rejected. Walk the missing SHIPPED step first. Mirrors
        # ``AcsOrderStatus._apply_order_status_transition`` — same gap.
        #
        # RETURNED-family events (returned / expired / missing / lost /
        # accepted-for-return) share the gap: the parcel physically
        # left us before it could come back, but the SHIPPED-mapping
        # event may never have been observed (missed webhook, or the
        # jump happened between polls) — verified for the ACS twin
        # against prod orders 179 & 189 (2026-07). The SHIPPED hop is
        # silent on this path: "your order is on the way" moments
        # before "your order was returned" would mislead; the RETURNED
        # transition sends its own status-update email.
        if (
            new_status in ("DELIVERED", "RETURNED")
            and current_status in _PRE_SHIPPED_STATUSES
        ):
            try:
                OrderLifecycleService.update_order_status(
                    order,
                    "SHIPPED",
                    silent_for_customer=new_status == "RETURNED",
                )
            except InvalidStatusTransitionError as exc:
                logger.warning(
                    "BoxNow: cannot bridge order=%s through SHIPPED "
                    "before %s (%r → SHIPPED): %s",
                    order.id,
                    new_status,
                    current_status,
                    exc,
                )
                return
            logger.info(
                "BoxNow: bridged order=%s through SHIPPED "
                "(%r → SHIPPED → %r; parcel event %r arrived without an "
                "observed shipped-mapping event)",
                order.id,
                current_status,
                new_status,
                str(mapped_state),
            )

        logger.info(
            "_apply_order_status_transition: order=%s %r → %r "
            "(boxnow_event=%r)",
            order.id,
            current_status,
            new_status,
            mapped_state,
        )
        try:
            OrderLifecycleService.update_order_status(order, new_status)
        except InvalidStatusTransitionError as exc:
            logger.warning(
                "_apply_order_status_transition: invalid transition for "
                "order=%s (%r → %r): %s — ignoring",
                order.id,
                current_status,
                new_status,
                exc,
            )
            return

        # BoxNow COD is paid at the locker: the customer must pay at
        # the APM terminal before the compartment opens, so a parcel
        # can only reach ``delivered`` after the money was collected.
        # (Unlike ACS, where the courier remits later and the nightly
        # COD reconcile confirms the payout — BoxNow's API has no
        # payout endpoint, and none is needed.)
        #
        # Then mirror AcsOrderStatus: auto-complete paid orders when the
        # carrier hands them DELIVERED. ``silent_for_customer=True``
        # because the customer just got the DELIVERED notifications in
        # this same transition.
        if new_status == "DELIVERED":
            if shipment.payment_mode == BoxNowPaymentMode.COD:
                cls._mark_cod_order_paid_on_delivery(shipment)
            OrderLifecycleService.maybe_advance_to_completed(
                order, silent_for_customer=True
            )

    @classmethod
    def _mark_cod_order_paid_on_delivery(cls, shipment: BoxNowShipment) -> None:
        """Flip a COD order's payment from PENDING to COMPLETED.

        BoxNow collects COD at the locker terminal *before* the
        compartment opens, so a ``delivered`` parcel event is proof of
        payment — no later remittance-reconcile step exists (or is
        offered by the BoxNow API). Mirrors
        ``AcsCod._mark_cod_order_paid_if_pending``: idempotent on
        ``payment_status == PENDING`` and fires ``order_paid`` so the
        Meta CAPI Purchase dispatch runs (COD orders are past the
        PENDING → PROCESSING transition that normally emits it).
        """
        order = shipment.order
        # BoxNow reports a delivery by the parcel id, so a delivered
        # parcel has one; the collection is recorded under it.
        parcel_id = shipment.parcel_id
        if not parcel_id:
            logger.error(
                "BoxNow COD delivered without a parcel id: shipment=%s "
                "order=%s not settled",
                shipment.pk,
                order.pk,
            )
            return
        # The status flip and the ledger row are one atomic step under the
        # order lock (``settle_cod_payment``); ``order_paid`` is only sent
        # by the call that settled it.
        if not OfflineSettlementService.settle_cod_payment(
            order,
            amount=shipment.amount_to_be_collected,
            provider=_COD_PAYMENT_METHOD,
            reference=parcel_id,
        ):
            return
        logger.info(
            "BoxNow COD delivered: order=%s payment_status PENDING -> "
            "COMPLETED (parcel=%s)",
            order.id,
            shipment.parcel_id,
        )
        order_paid.send(sender=type(order), order=order)

    @classmethod
    def _advance_pending_order_to_processing(cls, order: Order) -> None:
        """Bump a PENDING order to PROCESSING after voucher mint.

        See AcsOrderStatus._advance_pending_order_to_processing for the
        rationale — same UX guarantee for COD shoppers on the BoxNow
        path.
        """
        current_status = (
            Order.objects.filter(pk=order.pk)
            .values_list("status", flat=True)
            .first()
        )
        if current_status != "PENDING":
            return
        order.status = current_status
        try:
            OrderLifecycleService.update_order_status(order, "PROCESSING")
        except InvalidStatusTransitionError as exc:
            logger.warning(
                "BoxNow voucher mint: could not advance order=%s PENDING -> "
                "PROCESSING: %s",
                order.id,
                exc,
            )
