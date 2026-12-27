"""The ACS tracking poll."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from order.enum.status import OrderStatus
from order.models.order import Order
from order.signals import order_parcel_returned
from shipping.followed_parcel import order_follows
from shipping.locks import lock_with_order
from shipping.parcel_reports import note_replaced_parcel
from shipping_acs import client as acs_client
from shipping_acs import poll_schedule
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment, AcsTrackingEvent
from shipping_acs.services.order_status import AcsOrderStatus
from tenant import celery as tenant_celery
lazy from shipping_acs.tasks import tracking as tracking_tasks

logger = logging.getLogger(__name__)


# ``ACS_TrackingDetails`` checkpoint actions that ACS records BEFORE the
# parcel physically leaves the sender: label prints and the pickup-list
# print. Every other checkpoint (pickup scan, departure, hub, arrival at
# the branch, Smartpoint drop, SMS to the recipient, …) means the parcel
# is on its way. Read together with the summary because the summary
# alone is not enough: ``shipment_status=5`` with ``delivery_flag=0`` and
# no non-delivery reason is what ACS reports for a parcel waiting at a
# Smartpoint (prod order 284) and for one in the delivery branch's hands
# (prod order 287 until it was delivered), and the mapping leaves that
# at ``current`` — which for a parcel picked up between two polls is
# still ``new``. Prod order 83, never handed over in 121 days, carries
# exactly these two print checkpoints and nothing else.
_PRE_DISPATCH_CHECKPOINT_PREFIXES: tuple[str, ...] = ("ΕΚΤΥΠΩΣΗ",)


def _has_left_sender(details: list[dict[str, Any]]) -> bool:
    """True when the tracking history holds a checkpoint past the print.

    See ``_PRE_DISPATCH_CHECKPOINT_PREFIXES``. Only consulted when the
    summary still says ``new``; once ACS reports a clearer state the
    summary wins, and terminal states never come through here.
    """
    for row in details:
        action = (row.get("checkpoint_action") or "").strip().upper()
        if not action:
            continue
        if action.startswith(_PRE_DISPATCH_CHECKPOINT_PREFIXES):
            continue
        return True
    return False


def _event_fingerprint(
    *,
    shipment_id: int,
    event_time: str,
    action: str,
    location: str,
    notes: str = "",
) -> str:
    """Stable idempotency key for ``AcsTrackingEvent``.

    SHA-1 of the five fields that uniquely identify an
    ACS_TrackingDetails row.  Replaces BoxNow's ``webhook_message_id``
    since ACS doesn't issue per-event IDs.

    ``notes`` is included so two distinct events at the same
    ``event_time``/``action``/``location`` (e.g. delivery-attempt
    failures with different reason codes) land as separate rows
    instead of merging into one and losing the first event's notes.
    """
    blob = f"{shipment_id}|{event_time}|{action}|{location}|{notes}"
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


class AcsTracking:
    """Polling a shipment's tracking from ACS."""

    @classmethod
    def poll_shipment_tracking(cls, shipment: AcsShipment) -> AcsShipment:
        """Refresh tracking state + events for ``shipment``.

        Calls ``ACS_Trackingsummary`` for the snapshot and
        ``ACS_TrackingDetails`` for the history; idempotent via
        ``event_fingerprint``. Always updates ``last_polled_at`` and
        schedules the next poll (``next_poll_at``,
        ``shipping_acs.poll_schedule``): next run once ACS knows the
        voucher, backing off while it answers that it does not
        (``tracking_unknown_since``).

        ``shipment_state`` follows ACS, which reports the parcel's
        CURRENT leg rather than a monotonic sequence — only the terminal
        states (DELIVERED / RETURNED / CANCELED / LOST) are one-way, and
        a non-terminal state can legitimately move backwards when a
        delivery attempt fails. This docstring used to claim "forward
        transitions only", which was never true and is the reason the
        arrival notification was written as an edge trigger; see
        ``_maybe_notify_arrival``.

        The two ACS HTTP calls happen with **no DB transaction open
        and no row lock held** — under
        ``idle_in_transaction_session_timeout=10000ms`` a slow ACS
        response would otherwise abort the txn and lose the
        ``next_poll_at`` update, causing the shipment to be
        re-selected on the next batch and waste API budget.
        """
        # --- Phase 1: short read, no lock ---
        try:
            shipment = AcsShipment.objects.select_related("order").get(
                pk=shipment.pk
            )
        except AcsShipment.DoesNotExist:
            return shipment

        if not shipment.voucher_no:
            with transaction.atomic():
                AcsShipment.objects.filter(pk=shipment.pk).update(
                    last_polled_at=timezone.now()
                )
            shipment.refresh_from_db()
            return shipment

        polled_voucher = shipment.voucher_no

        # --- Phase 2: ACS API calls, outside any transaction ---
        client = acs_client.AcsClient()
        summary = client.tracking_summary(polled_voucher)
        details = client.tracking_details(polled_voucher)

        # --- Phase 3: persist atomically ---
        with transaction.atomic():
            shipment = lock_with_order(
                AcsShipment.objects.filter(pk=shipment.pk)
            )
            if shipment.voucher_no != polled_voucher:
                logger.info(
                    "poll_shipment_tracking: shipment=%s voucher changed "
                    "from %s to %s during poll — skipping stale answer.",
                    shipment.pk,
                    polled_voucher,
                    shipment.voucher_no,
                )
                return shipment

            was_back = shipment.is_back_in_store
            old_state = AcsShipmentState(shipment.shipment_state)
            new_state = AcsShipmentState.from_tracking_summary(
                summary, current=old_state
            )
            if new_state == AcsShipmentState.NEW and _has_left_sender(details):
                new_state = AcsShipmentState.IN_TRANSIT

            # Event upsert via fingerprint
            latest_event_at: datetime | None = shipment.last_event_at
            for row in details:
                event_time_raw = row.get("checkpoint_date_time")
                event_time = parse_datetime(event_time_raw or "")
                if event_time is None:
                    continue
                if event_time.tzinfo is None:
                    event_time = timezone.make_aware(event_time)

                action = (row.get("checkpoint_action") or "").strip()
                location = (row.get("checkpoint_location") or "").strip()
                notes = (row.get("checkpoint_notes") or "").strip()
                fingerprint = _event_fingerprint(
                    shipment_id=shipment.id,
                    event_time=event_time.isoformat(),
                    action=action,
                    location=location,
                    notes=notes,
                )
                AcsTrackingEvent.objects.update_or_create(
                    event_fingerprint=fingerprint,
                    defaults={
                        "shipment": shipment,
                        "event_time": event_time,
                        "checkpoint_action": action[:255],
                        "checkpoint_location": location[:255],
                        "notes": (row.get("checkpoint_notes") or "")[:5000],
                        "raw_payload": row,
                    },
                )
                if latest_event_at is None or event_time > latest_event_at:
                    latest_event_at = event_time

            delivery_date = parse_datetime(summary.get("delivery_date") or "")
            if delivery_date and delivery_date.tzinfo is None:
                delivery_date = timezone.make_aware(delivery_date)

            now = timezone.now()
            if summary or details:
                shipment.tracking_unknown_since = None
            elif shipment.tracking_unknown_since is None:
                shipment.tracking_unknown_since = now
            shipment.last_polled_at = now
            shipment.next_poll_at = poll_schedule.next_poll_at(
                now=now,
                unknown_since=shipment.tracking_unknown_since,
                returning=new_state == AcsShipmentState.RETURNED,
            )
            update_fields = [
                "last_polled_at",
                "next_poll_at",
                "tracking_unknown_since",
            ]
            if latest_event_at and latest_event_at != shipment.last_event_at:
                shipment.last_event_at = latest_event_at
                update_fields.append("last_event_at")
                # Tracking is moving again — re-arm the staleness
                # alert so a future stall alerts admins afresh.
                if shipment.stale_alert_sent:
                    shipment.stale_alert_sent = False
                    update_fields.append("stale_alert_sent")
            said_before = len(update_fields)
            if delivery_date and shipment.delivery_date != delivery_date:
                shipment.delivery_date = delivery_date
                update_fields.append("delivery_date")
            for field, key, size in (
                ("delivery_flag", "delivery_flag", 4),
                ("returned_flag", "returned_flag", 4),
                ("raw_shipment_status", "shipment_status", 8),
            ):
                answered = summary.get(key)
                # An empty answer takes back nothing ACS said before.
                if answered is None or answered == "":
                    continue
                value = str(answered)[:size]
                if value != getattr(shipment, field):
                    setattr(shipment, field, value)
                    update_fields.append(field)

            if new_state != old_state:
                shipment.shipment_state = new_state
                update_fields.append("shipment_state")
            if len(update_fields) > said_before:
                shipment.summary_changed_at = now
                update_fields.append("summary_changed_at")

            shipment.save(update_fields=update_fields)

            if new_state != old_state:
                AcsOrderStatus._apply_order_status_transition(shipment)
                cls._maybe_notify_arrival(shipment, new_state, old_state)
            if not was_back and shipment.is_back_in_store:
                if not order_follows(shipment):
                    note_replaced_parcel(shipment)
                order_parcel_returned.send(sender=Order, order=shipment.order)

        return shipment

    @classmethod
    def _maybe_notify_arrival(
        cls,
        shipment: AcsShipment,
        new_state: AcsShipmentState,
        old_state: AcsShipmentState,
    ) -> None:
        """Tell the customer once, on the first OUT_FOR_DELIVERY.

        Firing on the edge alone sent it again every time the parcel
        re-entered the state. ACS's ``shipment_status`` is a snapshot of
        the parcel's current leg, not a monotonic sequence, and only
        terminal states are protected from moving backwards — so a
        parcel loaded on a vehicle (4), returned to the depot at end of
        shift (3) and loaded again next morning (4) walked
        OUT_FOR_DELIVERY → AT_DESTINATION → OUT_FOR_DELIVERY and
        notified twice. Reproduced with exactly that sequence.

        The publish, then the mark, in one `on_commit` hook:
        `dispatch_on_commit` runs the mark as its `then`, once the publish
        has been HANDED OVER. A rolled-back poll neither sends nor marks.
        When the broker is unreachable the publish is kept as a
        `DeferredDispatch` that `redispatch_deferred_tasks` publishes
        again, so the notification is owed and will be sent, and the mark
        stops the next poll from queueing a second one. If the row cannot
        be written either there is no mark: the payload is in the log line
        and the parcel's next return to OUT_FOR_DELIVERY notifies. Marking
        BEFORE the publish would be the permanent silent miss, because the
        mark would outlive a message that never left. The remaining window
        is a process killed between the publish and the mark, which risks
        at most ONE duplicate (publish landed, mark did not), and
        `acs_send_arrival_notification` says outright that "both calls
        are idempotent enough for duplicate delivery to be acceptable".
        The bug being fixed here was SYSTEMATIC duplication on every
        depot cycle, which is a different thing from tolerating one.

        The `arrival_notified_at__isnull=True` predicate on the update
        keeps the mark idempotent.
        """
        if (
            new_state != AcsShipmentState.OUT_FOR_DELIVERY
            or old_state == AcsShipmentState.OUT_FOR_DELIVERY
            or shipment.arrival_notified_at is not None
            # Polled for its parcel's return only (``watched_return_q``).
            or shipment.order.status == OrderStatus.CANCELED
            # The customer waits for another parcel.
            or not order_follows(shipment)
        ):
            return

        shipment_pk = shipment.pk

        def _mark_notified() -> None:
            AcsShipment.objects.filter(
                pk=shipment_pk, arrival_notified_at__isnull=True
            ).update(arrival_notified_at=timezone.now())

        # `dispatch_on_commit` pins the schema HERE, at registration: this
        # runs under the per-tenant poll fanout, and an `on_commit` hook
        # fires after the request's schema context can unwind.
        tenant_celery.dispatch_on_commit(
            tracking_tasks.acs_send_arrival_notification,
            [shipment_pk],
            then=_mark_notified,
        )
