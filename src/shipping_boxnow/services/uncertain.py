"""Settling a creation of unknown outcome, and alerting staff to it."""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings
from django.core import cache as django_cache
from django.db import transaction
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from order.models.history import OrderHistory
from order.models.order import Order
from shipping import alerts as shipping_alerts
from shipping.locks import lock_with_order
from shipping.voucher_requests import remedy_with_a_button
from shipping_boxnow.enum import (
    BoxNowParcelState,
)
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
    BoxNowAuthError,
    BoxNowCancelRefusedError,
    BoxNowRetryableError,
)
from shipping_boxnow.models import (
    BoxNowShipment,
)
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.services.claims import BoxNowMintClaims
from shipping_boxnow.services.common import (
    CANCELED_ORDER_STATUS,
    delivery_terms,
)
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from shipping_boxnow.services.parcels import BoxNowParcels, ListedParcel

logger = logging.getLogger(__name__)


class BoxNowUncertainCreation:
    """Settling a creation of unknown outcome, and alerting staff to it."""

    @staticmethod
    def alert_credentials_refused(
        order_id: int, exc: BoxNowAuthError, *, waiting: int
    ) -> None:
        """Tell staff once that BoxNow refuses the store's credentials
        while creations of uncertain outcome wait to be settled.

        Once per ``BOXNOW_CREDENTIALS_ALERT_INTERVAL_SECONDS`` for the
        store, never per shipment or per run: every waiting shipment fails
        the same way until the credentials are fixed, and each settles by
        itself afterwards.
        """
        if not django_cache.cache.add(
            "boxnow:settle:credentials_refused",
            True,
            timeout=settings.BOXNOW_CREDENTIALS_ALERT_INTERVAL_SECONDS,
        ):
            return
        shipping_alerts.alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="BoxNow",
            error=format_lazy(
                _(
                    "BoxNow refused the store's credentials (HTTP {status}) "
                    "while {waiting} parcel creation(s) of uncertain outcome "
                    "waited to be settled"
                ),
                status=exc.status_code,
                waiting=waiting,
            ),
            remedy=_(
                "Check the store's BoxNow credentials (client id and "
                "secret). The waiting shipments are settled automatically "
                "once BoxNow accepts them."
            ),
        )

    @staticmethod
    def report_cancel_refused(
        order_id: int, error: str, *, refunded_in_full: bool = False
    ) -> None:
        """Tell staff that the parcel of an order that ships nothing (a
        canceled one, or with ``refunded_in_full`` a PROCESSING order whose
        payment all went back) was not canceled.

        The record ``ShipmentCancellation.cancel_attached_shipment`` leaves when
        the courier refuses an order's cancel: an ERROR line (the
        logged-errors alert) and a staff note on the order. Not the
        creation-failed email: nothing is to be created, and its remedy
        ("Create BoxNow parcel now") is the wrong one here.
        """
        why = "refunded in full" if refunded_in_full else "canceled"
        logger.error(
            "BoxNow did not cancel the parcel of %s order %s: %s",
            why,
            order_id,
            error,
            extra={"order_id": order_id, "carrier": "boxnow"},
        )
        order = Order.objects.filter(pk=order_id).first()
        if order is not None:
            OrderHistory.log_note(
                order=order,
                note=(
                    f"Order {why}, but BoxNow did not cancel its parcel "
                    f"or could not be asked: {error}. The parcel may still "
                    "be delivered; arrange its return with BoxNow."
                ),
            )

    @classmethod
    def settle_uncertain_creation(cls, shipment_pk: int) -> str:
        """Settle a creation whose outcome stayed uncertain past the settle
        time (#712).

        The creation task's retries back off for about 30 seconds, far
        inside ``BOXNOW_CREATION_SETTLE_SECONDS``, so nothing else asks
        BoxNow again once they run out. Once the stamp
        (``metadata['creation_uncertain_at']``) is older than the settle
        time, and no creation is in flight, BoxNow's answer is
        authoritative:

        - an order that ships nothing (``Order.ships_nothing``: canceled,
          or refunded in full): its shipment is cancelled
          (:meth:`_cancel_unsent_shipment`: a parcel BoxNow lists is
          cancelled there, none is a local cancel; staff are told of a
          refund's). A refusal is reported
          to staff (:meth:`report_cancel_refused`) and ends the
          uncertainty, so it is reported once;
        - a live order: the parcel is looked up under the creation's own
          claim. One live ``new`` parcel created for this shipment's terms
          is saved (:meth:`_persist_parcel`); none means nothing was
          created, so the uncertainty ends and staff are told to create it
          unless they were already told of a refusal; anything else is
          left to staff, who are told what BoxNow lists.

        A lookup BoxNow does not answer raises (the next run asks again;
        an outage resolves by itself and is seen by every BoxNow task, so
        no per-shipment count escalates it). A lookup BoxNow refuses would
        be refused on every run, so it is handed to staff at once. Returns
        the outcome: ``not_due``, ``canceled``, ``cancel_refused``,
        ``taken_over``, ``not_created``, ``not_taken_over`` or
        ``lookup_refused``.
        """
        with transaction.atomic():
            shipment = lock_with_order(
                BoxNowShipment.objects.filter(pk=shipment_pk)
            )
            metadata = shipment.metadata or {}
            age = BoxNowMintClaims._seconds_since(
                metadata.get("creation_uncertain_at")
            )
            if (
                shipment.has_parcel
                or shipment.parcel_state == BoxNowParcelState.CANCELED
                or age is None
                or age < settings.BOXNOW_CREATION_SETTLE_SECONDS
                or BoxNowMintClaims._creation_in_flight(metadata) is not None
            ):
                return "not_due"
            # Canceled, or its payment all went back (a full refund leaves
            # the order PROCESSING): BoxNow may hold its parcel, which
            # must not leave, so it is cancelled like a canceled order's.
            order_canceled = shipment.order.ships_nothing
            if not order_canceled:
                # The creation's own claim: no creation runs while BoxNow
                # is asked, and a cancel waits for it.
                shipment.metadata = {
                    **metadata,
                    "mint_started_at": timezone.now().isoformat(),
                }
                shipment.save(update_fields=["metadata", "updated_at"])

        if order_canceled:
            return cls._settle_for_an_order_that_ships_nothing(shipment)
        return cls._settle_for_a_live_order(shipment)

    @classmethod
    def _settle_for_an_order_that_ships_nothing(
        cls, shipment: BoxNowShipment
    ) -> str:
        """The half of :meth:`settle_uncertain_creation` for an order that
        ships nothing (``Order.ships_nothing``: canceled, or refunded in
        full)."""
        shipment = BoxNowShipment.objects.select_related("order").get(
            pk=shipment.pk
        )
        if shipment.has_parcel:
            return "canceled"
        if not shipment.order.ships_nothing:
            # A refund reversed since the decision (taken with no creation
            # claim): the order ships again, and the next run settles it
            # as a live order's creation.
            return "not_due"
        refunded_in_full = shipment.order.status != CANCELED_ORDER_STATUS
        try:
            BoxNowCancellation._cancel_unsent_shipment(
                shipment,
                reason=(
                    "The order's payment was refunded in full before "
                    "its parcel was created."
                    if refunded_in_full
                    else "The order was canceled before its parcel was created."
                ),
            )
        except BoxNowCancelRefusedError as exc:
            cls.report_cancel_refused(
                shipment.order_id,
                exc.message,
                refunded_in_full=refunded_in_full,
            )
            return "cancel_refused"
        if refunded_in_full:
            BoxNowCancellation._note_shipment_canceled_for_a_refund(
                shipment.order
            )
        return "canceled"

    @classmethod
    def _settle_unless_canceled(
        cls, shipment_pk: int, *, parcels_listed: bool
    ) -> tuple[bool, bool]:
        """Settle a live order's creation as not taken over, in one step
        under the order's and the shipment's locks, unless the order was
        canceled while the sweep asked BoxNow.

        Returns ``(order_canceled, staff_told)``. Canceled: only the
        sweep's claim is released, for the cancel to run. Live: the claim
        and the stamp are cleared in the same step that saw the order live,
        so no cancel can land between the decision and the settle; the
        caller sends its alert after this commits. When BoxNow listed
        parcels (``parcels_listed``) that were not taken over, the creation
        is handed to staff (``BoxNowMintClaims.STAFF_CHECK_KEY``): the
        shipment keeps the order's delivery locked until they check.
        """
        with transaction.atomic():
            shipment = lock_with_order(
                BoxNowShipment.objects.filter(pk=shipment_pk)
            )
            metadata = shipment.metadata or {}
            if shipment.order.ships_nothing:
                shipment.metadata = {**metadata, "mint_started_at": None}
                shipment.save(update_fields=["metadata", "updated_at"])
                return True, False
            told = cls._staff_told_of_the_failure(metadata)
            shipment.metadata = {
                **metadata,
                "mint_started_at": None,
                "creation_uncertain_at": None,
                **(
                    {
                        BoxNowMintClaims.STAFF_CHECK_KEY: (
                            timezone.now().isoformat()
                        )
                    }
                    if parcels_listed
                    else {}
                ),
            }
            shipment.save(update_fields=["metadata", "updated_at"])
            return False, told

    @classmethod
    def _settle_for_a_live_order(cls, shipment: BoxNowShipment) -> str:
        """The live-order half of :meth:`settle_uncertain_creation`; the
        caller holds the creation claim."""
        order = shipment.order
        try:
            live = BoxNowParcels._live_parcels_at_boxnow(order.id)
        except BoxNowRetryableError, BoxNowAuthError:
            # No answer, or the store's credentials refused: nothing was
            # said about the parcel, so the next run asks again.
            BoxNowMintClaims._release_mint_claim(shipment.pk)
            raise
        except BoxNowAPIError as exc:
            # A refusal would be the same on every run: staff now.
            BoxNowMintClaims._hand_to_staff(shipment.pk)
            shipping_alerts.alert_admins_shipment_creation_failed(
                order_id=order.id,
                carrier="BoxNow",
                error=format_lazy(
                    _(
                        "The parcel creation had an uncertain outcome, and "
                        "BoxNow refused the lookup of the order's parcels: "
                        "{error}"
                    ),
                    error=exc.message,
                ),
                remedy=cls._remedy_of_a_check(order),
            )
            return "lookup_refused"
        except Exception:
            BoxNowMintClaims._release_mint_claim(shipment.pk)
            raise

        match live:
            case [
                ListedParcel(parcel_id, BoxNowParcelState.NEW, False, terms)
            ] if terms == cls._shipment_terms(shipment):
                BoxNowShipmentCreation._persist_parcel(
                    order,
                    shipment.pk,
                    delivery_request_id=None,
                    parcel_id=parcel_id,
                    record={
                        "adopted_parcel": {
                            "parcel_id": parcel_id,
                            "state": BoxNowParcelState.NEW.value,
                            "adopted_at": timezone.now().isoformat(),
                        },
                    },
                )
                logger.info(
                    "settle_uncertain_creation: order=%s took over parcel_id=%s",
                    order.id,
                    parcel_id,
                    extra={"order_id": order.id, "carrier": "boxnow"},
                )
                return "taken_over"
            case _:
                pass

        # A take-over above re-reads the order itself (_persist_parcel);
        # anything else is decided for an order that may have been
        # canceled while BoxNow answered, in one locked step.
        canceled, told = cls._settle_unless_canceled(
            shipment.pk, parcels_listed=bool(live)
        )
        if canceled:
            shipment.refresh_from_db()
            return cls._settle_for_an_order_that_ships_nothing(shipment)

        match live:
            case []:
                if not told:
                    shipping_alerts.alert_admins_shipment_creation_failed(
                        order_id=order.id,
                        carrier="BoxNow",
                        error=_(
                            "The parcel creation had an uncertain outcome "
                            "and BoxNow lists no parcel for the order after "
                            "the settle time, so none was created"
                        ),
                        remedy=remedy_with_a_button(
                            Order.objects.get(pk=order.pk),
                            _(
                                "Press “Create BoxNow parcel now” on the "
                                "order's BoxNow shipment."
                            ),
                        ),
                    )
                return "not_created"
            case _:
                listed = ", ".join(
                    f"{parcel.parcel_id} ({parcel.state})" for parcel in live
                )
                shipping_alerts.alert_admins_shipment_creation_failed(
                    order_id=order.id,
                    carrier="BoxNow",
                    error=format_lazy(
                        _(
                            "The parcel creation had an uncertain outcome, "
                            "and BoxNow lists parcels for the order "
                            "({parcels}) that are not one new parcel created "
                            "for this shipment's terms, so none was taken over"
                        ),
                        parcels=listed,
                    ),
                    remedy=cls._remedy_of_a_check(order),
                )
                return "not_taken_over"

    @staticmethod
    def _remedy_of_a_check(order: Order) -> StrOrPromise:
        """What staff do with parcels only they can tell apart."""
        return remedy_with_a_button(
            Order.objects.get(pk=order.pk),
            _(
                "Check the order's parcels with BoxNow, and press "
                "“Create BoxNow parcel now” on the order's BoxNow "
                "shipment only if BoxNow holds none for it."
            ),
            anyway=_(
                "Check the order's parcels with BoxNow, and cancel there "
                "any that is not used."
            ),
        )

    @staticmethod
    def _shipment_terms(shipment: BoxNowShipment) -> dict[str, Any]:
        """This shipment's terms as :func:`delivery_terms` reads them from
        a creation payload, to compare with a listed parcel's."""
        return delivery_terms(
            {
                "destination": {"locationId": shipment.locker_external_id},
                "paymentMode": shipment.payment_mode,
                "amountToBeCollected": str(
                    shipment.amount_to_be_collected.amount
                ),
            }
        )

    @staticmethod
    def _staff_told_of_the_failure(metadata: dict) -> bool:
        """Whether staff were alerted about the last creation failure, as
        :meth:`record_staff_alerted` recorded it. Read from the record,
        never from a status range: the creation task alerts on every
        ``BoxNowAPIError`` it does not retry, an unreadable answer (status
        200) and an auth failure with a 5xx included."""
        last_error = metadata.get("last_error")
        return (
            isinstance(last_error, dict)
            and last_error.get("staff_alerted") is True
        )

    @staticmethod
    def record_staff_alerted(order_id: int) -> None:
        """Mark the order's shipment's ``last_error`` as one staff were
        alerted about, so the sweep does not alert about it again."""
        with transaction.atomic():
            shipment = (
                BoxNowShipment.objects.select_for_update()
                .filter(order_id=order_id)
                .first()
            )
            if shipment is None:
                return
            last_error = (shipment.metadata or {}).get("last_error")
            if not isinstance(last_error, dict):
                return
            shipment.metadata = {
                **shipment.metadata,
                "last_error": {**last_error, "staff_alerted": True},
            }
            shipment.save(update_fields=["metadata", "updated_at"])
