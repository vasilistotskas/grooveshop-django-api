"""Asking BoxNow for an order's parcel (the three-phase mint)."""

from __future__ import annotations

import logging
from typing import Any, NoReturn

from django.db import transaction
from django.utils import timezone
from djmoney.money import Money

from emails import sender as email_sender
from order.models.order import Order
from shipping.exceptions import (
    ShipmentAwaitingPaymentError,
    ShipmentNotNeededError,
    VoucherNotRequestedError,
)
from shipping.locks import lock_with_order
from shipping.parcel_reports import start_processing
from shipping.services import DELIVERY_NOTES_MAX_LEN, sanitize_delivery_notes
from shipping.voucher_requests import (
    drop_parcel_here,
    may_request,
    why_not_requested,
    without_parcel_here,
)
from shipping_boxnow import client as boxnow_client
from shipping_boxnow.enum import (
    BoxNowParcelState,
    BoxNowPaymentMode,
)
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
    BoxNowBusyError,
    BoxNowConfigError,
    BoxNowError,
    BoxNowRetryableError,
    BoxNowUnresolvedParcelError,
)
from shipping_boxnow.models import (
    BoxNowLocker,
    BoxNowShipment,
)
from shipping_boxnow.services import common
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.services.claims import BoxNowMintClaims
from shipping_boxnow.services.common import (
    CANCELED_ORDER_STATUS,
    audit_envelope,
    boxnow_order_number,
    delivery_terms,
    format_parcel_weight_kg,
    last_error_record,
)
from shipping_boxnow.services.parcels import BoxNowParcels, ListedParcel
from tenant import credentials as tenant_credentials

logger = logging.getLogger(__name__)


#: BoxNow's answer to a creation under an ``orderNumber`` it already holds:
#: "Order number conflict. You are trying to create a delivery request for
#: order ID that has already been created." (API Manual v7.2, §5, p. 21;
#: partner-api-1.68.yaml, the 400 codes).
_ORDER_NUMBER_CONFLICT = "P410"


class BoxNowShipmentCreation:
    """Asking BoxNow for an order's parcel (the three-phase mint)."""

    @classmethod
    def create_shipment_for_order(cls, order: Order) -> BoxNowShipment:
        """
        Call BoxNow's delivery-request API and persist the IDs on the
        shipment row.

        Three-phase design — mirrors
        :meth:`AcsVoucherMinting.create_voucher_for_order`
        — that survives a connection-level failure between the API
        success and the local save:

        1. **Claim** — short atomic block: lock the shipment row,
           short-circuit on an existing parcel (``has_parcel``) or a
           CANCELED shipment, and stamp
           ``metadata['mint_started_at']``. The claim prevents two
           concurrent Celery workers from both POSTing to BoxNow and
           minting duplicate parcels.
        2. **API call** — no DB lock, no open transaction. Network
           latency or ``idle_in_transaction_session_timeout`` can no
           longer roll back the local save after BoxNow already minted
           the parcel — the orphan-parcel risk goes away.
        3. **Persist** — fresh atomic + ``select_for_update`` race
           check. If another worker has already saved a delivery_request_id
           (the claim TTL expired during a slow API), our request becomes
           the duplicate and is recorded for manual reconciliation
           (BoxNow has no programmatic "delete delivery request" before
           it's finalised; ``cancel_shipment`` is the cleanup path).

        Idempotency: a shipment that already has a ``delivery_request_id``
        or a ``parcel_id`` is returned unchanged, and so is one that is
        CANCELED with none (staff canceled it before this creation ran; the
        reissue resets it to PENDING_CREATION first). A P410 (duplicate order
        number) means BoxNow already holds a delivery request under this
        ``orderNumber``, most often our own earlier request whose answer
        was lost: :meth:`_take_over_existing_parcel` looks it up and saves
        its parcel, or refuses as before (#606).
        """
        # A canceled order gets no parcel: finish its cancel instead.
        if (
            finished := BoxNowCancellation._cancel_for_a_canceled_order(order)
        ) is not None:
            return finished

        # ---- Phase 1: claim ----------------------------------------------
        with transaction.atomic():
            try:
                shipment: BoxNowShipment = lock_with_order(
                    BoxNowShipment.objects.filter(order_id=order.pk)
                )
            except BoxNowShipment.DoesNotExist as exc:
                raise ValueError(
                    f"Order {order.id} has no BoxNow shipment row. "
                    "Create a BoxNowShipment at order-creation time."
                ) from exc

            # The order the caller read before this lock can predate an
            # edit that committed while it waited. The request and its
            # amounts use the locked one.
            order = shipment.order

            if shipment.has_parcel:
                logger.info(
                    "create_shipment_for_order: order=%s already has "
                    "parcel_id=%s delivery_request_id=%s — returning "
                    "existing shipment",
                    order.id,
                    shipment.parcel_id,
                    shipment.delivery_request_id,
                )
                return shipment

            # Never create a parcel for an order the shopper still owes
            # online: a prepaid parcel collects nothing at the locker.
            # ``shipment.order`` was loaded under this lock, so a payment
            # that landed a moment ago is seen.
            if shipment.order.awaits_online_payment:
                raise ShipmentAwaitingPaymentError(order.id)
            # Nor for an order that ships nothing but is not canceled
            # (``_cancel_for_a_canceled_order`` finishes that one): its
            # payment all went back, which leaves the order PROCESSING.
            if shipment.order.ships_nothing:
                raise ShipmentNotNeededError(order.id)

            # A parcel BoxNow may still hold (created after a cancel, or
            # beside the saved one) is settled by staff first: a new
            # parcel is not a statement about it. Judged on the locked row.
            if BoxNowMintClaims.holds_an_unresolved_parcel(
                shipment.metadata or {}
            ):
                raise BoxNowUnresolvedParcelError(
                    f"BoxNow may still hold a parcel for shipment "
                    f"{shipment.pk} (order {order.id}) that was created after "
                    "its cancel or beside another: check with BOX NOW and "
                    "release the order's delivery lock before a new parcel "
                    "is created."
                )

            # A canceled shipment gets no parcel: staff canceled it, and
            # the reissue (``reset_shipment_for_reissue``) moves it back to
            # PENDING_CREATION before it dispatches a creation, so a
            # creation that finds the row still CANCELED is a dispatch from
            # before the cancel (a delayed task, a retry, a redelivery).
            # Judged on the locked row, before any claim is stamped and
            # before any BoxNow call, and after the unresolved-parcel check
            # above, which still reaches staff for a parcel BoxNow may hold.
            if shipment.parcel_state == BoxNowParcelState.CANCELED:
                logger.info(
                    "create_shipment_for_order: shipment=%s (order=%s) was "
                    "canceled — no parcel is created for it; reissue it to "
                    "ship the order",
                    shipment.pk,
                    order.id,
                    extra={
                        "order_id": order.id,
                        "shipment_pk": shipment.pk,
                        "carrier": "boxnow",
                        "phase": "phase1_canceled_shipment",
                    },
                )
                return shipment

            metadata = shipment.metadata or {}
            age = BoxNowMintClaims._claim_age(metadata)
            if (
                age is not None
                and age < BoxNowMintClaims._MINT_CLAIM_TTL_SECONDS
            ):
                # Another worker is mid-flight. Surface as retryable
                # so Celery backs off and re-checks. ``status_code=
                # 409`` matches the semantic ("conflict — work already
                # in progress"); nothing inspects it for routing.
                raise BoxNowBusyError(
                    409,
                    message=(
                        f"BoxNow mint already in flight for order "
                        f"{order.id} (started {age:.1f}s ago) — "
                        "deferring to that worker."
                    ),
                )

            # Nor for an order whose parcel goes some other way: the new
            # one's number would take the place of the one its customer
            # follows. An earlier request BoxNow may have taken is not asked
            # again either: the sweep settles it
            # (``BoxNowUncertainCreation``), and one whose worker stopped is
            # handed to it here.
            refusal = None
            if may_request(shipment):
                cls._claim(shipment, stale_claim_age=age)
            else:
                drop_parcel_here(shipment)
                if age is not None:
                    shipment.metadata = {
                        **shipment.metadata,
                        "mint_started_at": None,
                        "creation_uncertain_at": timezone.now().isoformat(),
                    }
                    shipment.save(update_fields=["metadata", "updated_at"])
                refusal = VoucherNotRequestedError(
                    order.id,
                    why=why_not_requested(order),
                    asked_before=bool(
                        shipment.metadata.get("creation_uncertain_at")
                    ),
                )
        if refusal is not None:
            raise refusal

        # ---- Phase 2: API call (no transaction, no lock) -----------------
        bn_creds = tenant_credentials.box_now_credentials()
        notify_phone = bn_creds["notify_phone"]
        site_name = tenant_credentials.tenant_site_name() or "GrooveShop"
        warehouse_id = str(bn_creds["warehouse_id"])
        amount_due = getattr(order, "amount_due", None)
        invoice_value = str(amount_due.amount) if amount_due else "0.00"
        # ``notifyOnAccepted`` is the PARTNER (operations) email per
        # BoxNow API §3.4 — BoxNow sends us the success-notification +
        # PDF label here. The customer gets BoxNow's own customer-facing
        # notifications via ``destination.contactEmail`` / ``contactNumber``.
        partner_notify_email = (
            tenant_credentials.tenant_contact_email()
            or email_sender.from_address()
        )

        # BoxNow P408 rejects ``amountToBeCollected`` outside (0, 5000).
        # For PREPAID parcels the courier shouldn't collect anything;
        # force ``"0.00"`` so a prepaid cart over €5000 still mints.
        # COD parcels carry the real amount and are pre-validated at
        # row creation time (carrier.create_shipment_row).
        if shipment.payment_mode == BoxNowPaymentMode.PREPAID:
            amount_to_collect_str = "0.00"
        else:
            amount_to_collect_str = str(shipment.amount_to_be_collected.amount)

        # Anchor log for the COD-vs-PREPAID decision so a future
        # "why did the locker collect €0 / the wrong amount?" question
        # can be answered from logs alone. ``payment_mode`` is the
        # canonical discriminator; ``amount_to_be_collected`` is what
        # the courier will actually charge at the locker.
        logger.info(
            "BoxNow deliveryRequest amount: order=%s payment_mode=%s "
            "amount_to_collect=%s",
            order.id,
            shipment.payment_mode,
            amount_to_collect_str,
            extra={
                "order_id": order.id,
                "carrier": "boxnow",
                "payment_mode": shipment.payment_mode,
                "amount_to_collect": amount_to_collect_str,
                "pay_way_code": getattr(
                    getattr(order, "pay_way", None),
                    "provider_code",
                    None,
                ),
            },
        )

        # BoxNow's ``description`` field carries free-text per-delivery
        # context (per API Manual §6.3.1 example). For us that's the
        # customer's checkout note ("ring twice", "leave with porter")
        # — captured on ``Order.customer_notes`` and previously dropped
        # on the floor between Django and the carrier (reported by the
        # site owner 2026-05-16). Shared helper trims + caps to keep
        # the partner-portal box readable.
        payload: dict[str, Any] = {
            "orderNumber": boxnow_order_number(order.id),
            "description": sanitize_delivery_notes(order.customer_notes),
            "invoiceValue": invoice_value,
            "paymentMode": shipment.payment_mode,
            "amountToBeCollected": amount_to_collect_str,
            "notifyOnAccepted": partner_notify_email,
            "origin": {
                **({"contactNumber": notify_phone} if notify_phone else {}),
                "contactEmail": partner_notify_email,
                "contactName": site_name,
                "locationId": warehouse_id,
            },
            "destination": {
                "contactNumber": str(order.phone) if order.phone else "",
                "contactEmail": order.email or "",
                "contactName": (
                    f"{order.first_name} {order.last_name}".strip()
                ),
                "locationId": shipment.locker_external_id,
            },
            "items": [
                {
                    "id": str(order.id),
                    "name": "voucher",
                    "value": invoice_value,
                    "compartmentSize": shipment.compartment_size,
                    # BoxNow API §3.4 expects parcel weight in
                    # **kilograms** (decimal). Empirically: their voucher
                    # template prints the raw value with a ``kg`` label
                    # and 2-decimal formatting, so 189 g → ``189.00 kg``
                    # (NOT 0.19 kg). We store grams internally for
                    # precision and convert to kilograms here.
                    "weight": format_parcel_weight_kg(shipment.weight_grams),
                }
            ],
        }

        logger.info(
            "create_shipment_for_order: creating delivery request "
            "for order=%s locker=%s",
            order.id,
            shipment.locker_external_id,
        )
        try:
            response = boxnow_client.BoxNowClient().create_delivery_request(
                payload
            )
        except BoxNowAPIError as exc:
            if exc.code == _ORDER_NUMBER_CONFLICT:
                # BoxNow already holds a delivery request under this
                # orderNumber: most often our own earlier request whose
                # answer was lost (a read timeout or a 5xx, then this
                # retry). The claim is still ours while we look.
                return cls._take_over_existing_parcel(
                    order, shipment.pk, payload=payload, conflict=exc
                )
            # Say WHICH locker and WHOSE catalogue it came from. A
            # rejected locker is almost always one of two things: an id
            # we never synced, or an id synced from a different BoxNow
            # account. Both are answerable here, and answering them in
            # the log turns a support ticket into a glance.
            known = (
                BoxNowLocker.objects.filter(
                    external_id=shipment.locker_external_id
                )
                .values("id", "is_active", "last_synced_at")
                .first()
            )
            logger.error(
                "BoxNow API error creating delivery request for order %s: %s "
                "(locker=%s partner=%s known_locally=%s)",
                order.id,
                exc,
                shipment.locker_external_id,
                boxnow_client.BoxNowClient().partner_id,
                known or "NO — never synced under these credentials",
                extra={
                    "order_id": order.id,
                    "boxnow_code": exc.code,
                    "boxnow_message": exc.message,
                    "boxnow_locker_external_id": shipment.locker_external_id,
                    "boxnow_locker_known_locally": bool(known),
                },
            )
            # A 5xx or a lost answer may have created the parcel: the
            # outcome is uncertain (#690). A refusal says only that THIS
            # request created nothing, not that an earlier one whose
            # answer was lost did not, so it leaves a stamp as it is.
            BoxNowMintClaims._release_mint_claim(
                shipment.pk,
                last_error=last_error_record(exc),
                outcome_uncertain=isinstance(exc, BoxNowRetryableError),
            )
            raise
        except Exception:
            # Not a classified answer: the request may have reached
            # BoxNow. Drop the claim so the next Celery retry can
            # re-acquire it, and keep the outcome uncertain.
            BoxNowMintClaims._release_mint_claim(
                shipment.pk, outcome_uncertain=True
            )
            raise

        delivery_request_id: str = response["id"]
        parcel_id: str = response["parcels"][0]["id"]

        # ---- Phase 3: persist atomically ---------------------------------
        shipment = cls._persist_parcel(
            order,
            shipment.pk,
            delivery_request_id=delivery_request_id,
            parcel_id=parcel_id,
            record={
                "create_response": response,
                "create_request": audit_envelope(payload),
            },
        )

        sent_notes = payload.get("description", "") or ""
        raw_notes_len = len(order.customer_notes or "")
        # ``notes_truncated`` derives from the post-sanitize length —
        # mirrors AcsVoucherMinting for the same reason.
        logger.info(
            "create_shipment_for_order: parcel minted for order=%s "
            "delivery_request_id=%s parcel_id=%s",
            order.id,
            delivery_request_id,
            parcel_id,
            extra={
                "order_id": order.id,
                "shipment_pk": shipment.pk,
                "carrier": "boxnow",
                "phase": "phase3_minted",
                "delivery_request_id": delivery_request_id,
                "parcel_id": parcel_id,
                "notes_chars_raw": raw_notes_len,
                "notes_chars_sent": len(sent_notes),
                "notes_truncated": len(sent_notes) >= DELIVERY_NOTES_MAX_LEN,
            },
        )
        return shipment

    @staticmethod
    def _claim(
        shipment: BoxNowShipment, *, stale_claim_age: float | None
    ) -> None:
        """Take the creation of *shipment*, a row the caller holds locked with
        its order. *stale_claim_age* is of a claim past its time that this one
        replaces."""
        order = shipment.order
        # Before the claim is stamped, so a store that fills the
        # field in can dispatch again at once instead of waiting
        # out a claim nobody holds.
        if missing := common.missing_credentials():
            raise BoxNowConfigError(
                "Missing required Tenant BoxNow fields: " + ", ".join(missing)
            )

        if stale_claim_age is not None:
            # TTL expired but no parcel was saved. A prior worker
            # likely crashed AFTER BoxNow created the parcel but
            # BEFORE Phase 3 saved. BoxNow then answers this mint
            # with P410 and the parcel is taken over
            # (``_take_over_existing_parcel``).
            logger.warning(
                "create_shipment_for_order: stale mint_started_at "
                "for order=%s (age=%.1fs > TTL=%ds) without a "
                "parcel — re-minting; a parcel the earlier attempt "
                "created answers P410 and is taken over.",
                order.id,
                stale_claim_age,
                BoxNowMintClaims._MINT_CLAIM_TTL_SECONDS,
                extra={
                    "order_id": order.id,
                    "shipment_pk": shipment.pk,
                    "carrier": "boxnow",
                    "phase": "phase1_stale_claim",
                    "claim_age_seconds": stale_claim_age,
                },
            )

        metadata = shipment.metadata or {}
        claimed = {
            **metadata,
            "mint_started_at": timezone.now().isoformat(),
        }
        last_error = metadata.get("last_error")
        if isinstance(last_error, dict) and "staff_alerted" in last_error:
            # A new attempt: if it fails too, staff hear about that
            # failure, from the task or the sweep.
            claimed["last_error"] = {
                key: value
                for key, value in last_error.items()
                if key != "staff_alerted"
            }
        shipment.metadata = claimed
        update_fields = ["metadata", "updated_at"]

        # COD collects the customer's ACTUAL payable at the locker,
        # which is ``amount_due`` (order total minus any redeemed
        # loyalty discount) — NOT ``total_price`` (pre-discount).
        # Using total_price overcharged every discounted COD order by
        # the discount and disagreed with ``invoiceValue`` below
        # (also amount_due). Mirrors the ACS COD sync
        # (src/shipping_acs/services/minting.py) including the ``> 0`` guard
        # that keeps the amount inside BoxNow's valid (0, 5000) range.
        # Filled here (not at row creation) because amount_due is
        # only persisted after the create_shipment_row hook fires.
        # Idempotent: re-runs see the existing non-zero amount and
        # skip the recompute.
        #
        # An order that owes nothing is asked nothing, whatever its pay way:
        # one sent for payment at the locker can be paid online before its
        # parcel is created.
        amount_due = getattr(order, "amount_due", None)
        if (
            shipment.payment_mode == BoxNowPaymentMode.COD
            and order.remaining_amount.amount <= 0
        ):
            shipment.payment_mode = BoxNowPaymentMode.PREPAID
            shipment.amount_to_be_collected = Money(
                0, shipment.amount_to_be_collected.currency
            )
            update_fields.extend(
                [
                    "payment_mode",
                    "amount_to_be_collected",
                    "amount_to_be_collected_currency",
                ]
            )
        elif (
            shipment.payment_mode == BoxNowPaymentMode.COD
            and shipment.amount_to_be_collected.amount == 0
            and amount_due
            and amount_due.amount > 0
        ):
            shipment.amount_to_be_collected = amount_due
            update_fields.extend(
                [
                    "amount_to_be_collected",
                    "amount_to_be_collected_currency",
                ]
            )

        shipment.save(update_fields=update_fields)

    @classmethod
    def _persist_parcel(
        cls,
        order: Order,
        shipment_pk: int,
        *,
        delivery_request_id: str | None,
        parcel_id: str,
        record: dict[str, Any],
    ) -> BoxNowShipment:
        """Phase 3 of a creation: save the parcel BoxNow holds for us.

        ``record`` is merged into ``metadata`` (what BoxNow answered, what
        was sent). Re-reads the row under its lock: a row that already
        holds this parcel is returned unchanged, and one that holds a
        different parcel (another worker raced past the claim TTL) keeps
        it and records ours under ``orphan_delivery_requests`` for manual
        reconciliation.

        A row cancelled while BoxNow answered (a cancel once the claim's
        TTL ran out), or whose order was canceled meanwhile (an order
        cancel goes on when the courier step is refused), is CANCELED and
        stays so: the parcel is recorded under
        ``metadata['minted_after_cancel']`` and, with the lock released,
        cancelled at BoxNow (:meth:`_cancel_parcel_minted_after_cancel`).

        Every branch knows the creation's outcome, so each clears
        ``metadata['creation_uncertain_at']`` (#690).
        """
        with transaction.atomic():
            shipment = lock_with_order(
                BoxNowShipment.objects.filter(pk=shipment_pk)
            )
            if shipment.parcel_id == parcel_id:
                # Saved already (another path got there first): the
                # outcome is known here too, so the claim and any
                # uncertainty stamp go, as in every branch below.
                metadata = shipment.metadata or {}
                if metadata.get("mint_started_at") or metadata.get(
                    "creation_uncertain_at"
                ):
                    shipment.metadata = {
                        **metadata,
                        "mint_started_at": None,
                        "creation_uncertain_at": None,
                    }
                    shipment.save(update_fields=["metadata", "updated_at"])
                return shipment

            # The order row is locked first (lock_with_order), so an
            # order cancel still in its transaction is waited for and then
            # seen.
            # Canceled, or refunded in full, meanwhile (Order.ships_nothing).
            order_canceled = shipment.order.ships_nothing
            canceled_meanwhile = (
                shipment.parcel_state == BoxNowParcelState.CANCELED
                or order_canceled
            )
            refunded_in_full = (
                order_canceled
                and shipment.order.status != CANCELED_ORDER_STATUS
            )
            if canceled_meanwhile:
                logger.warning(
                    "create_shipment_for_order: shipment=%s (order=%s) or "
                    "its order was %s while BoxNow created parcel_id=%s — "
                    "keeping the cancel and cancelling the parcel at BoxNow.",
                    shipment.pk,
                    order.id,
                    "refunded in full" if refunded_in_full else "canceled",
                    parcel_id,
                )
                shipment.metadata = {
                    **shipment.metadata,
                    "minted_after_cancel": [
                        *shipment.metadata.get("minted_after_cancel", []),
                        {
                            "delivery_request_id": delivery_request_id,
                            "parcel_id": parcel_id,
                            "minted_at": timezone.now().isoformat(),
                        },
                    ],
                    "mint_started_at": None,
                    "creation_uncertain_at": None,
                }
                if shipment.parcel_state == BoxNowParcelState.CANCELED:
                    shipment.save(update_fields=["metadata", "updated_at"])
                else:
                    # The order was canceled, its shipment not yet: record
                    # it, so no later creation treats the row as waiting.
                    BoxNowCancellation._record_cancel(
                        shipment,
                        reason=(
                            "The order's payment was refunded in full while "
                            "BoxNow created its parcel."
                            if refunded_in_full
                            else "The order was canceled while BoxNow "
                            "created its parcel."
                        ),
                    )
                    if refunded_in_full:
                        BoxNowCancellation._note_shipment_canceled_for_a_refund(
                            shipment.order
                        )

            elif shipment.parcel_id:
                logger.error(
                    "create_shipment_for_order: race detected for order=%s "
                    "— another worker persisted parcel_id=%s while we "
                    "minted %s. Recording orphan for ops review.",
                    order.id,
                    shipment.parcel_id,
                    parcel_id,
                )
                # The orphan entry keeps the order's delivery locked until
                # staff cancel that parcel and release it
                # (``BoxNowMintClaims.holds_an_unresolved_parcel``), so
                # canceling the first parcel does not unlock it.
                orphans = shipment.metadata.get("orphan_delivery_requests", [])
                orphans.append(
                    {
                        "delivery_request_id": delivery_request_id,
                        "parcel_id": parcel_id,
                        "minted_at": timezone.now().isoformat(),
                    }
                )
                shipment.metadata = {
                    **shipment.metadata,
                    "orphan_delivery_requests": orphans,
                    "mint_started_at": None,
                    "creation_uncertain_at": None,
                }
                shipment.save(update_fields=["metadata", "updated_at"])
                return shipment

            else:
                shipment.delivery_request_id = delivery_request_id
                shipment.parcel_id = parcel_id
                shipment.parcel_state = BoxNowParcelState.NEW
                shipment.last_event_at = timezone.now()
                shipment.metadata = {
                    **without_parcel_here(shipment.metadata),
                    **record,
                    "last_error": None,
                    "mint_started_at": None,
                    "creation_uncertain_at": None,
                    # The parcel is saved: what was handed to staff is known.
                    BoxNowMintClaims.STAFF_CHECK_KEY: None,
                }
                shipment.save(
                    update_fields=[
                        "delivery_request_id",
                        "parcel_id",
                        "parcel_state",
                        "last_event_at",
                        "metadata",
                        "updated_at",
                    ]
                )

                # ``add_tracking_info`` issues its own save inside this txn.
                order.add_tracking_info(
                    tracking_number=parcel_id,
                    shipping_carrier="boxnow",
                )
                start_processing(order)

        if canceled_meanwhile:
            return cls._cancel_parcel_minted_after_cancel(
                shipment_pk,
                delivery_request_id=delivery_request_id,
                parcel_id=parcel_id,
            )
        return shipment

    @classmethod
    def _cancel_parcel_minted_after_cancel(
        cls,
        shipment_pk: int,
        *,
        delivery_request_id: str | None,
        parcel_id: str,
    ) -> BoxNowShipment:
        """Cancel at BoxNow a parcel created for a shipment cancelled meanwhile.

        Runs with no lock held, then records the outcome on the
        ``minted_after_cancel`` entry :meth:`_persist_parcel` wrote (which
        keeps the order's delivery locked from the moment it is written until
        ``canceled_at_boxnow`` is set or staff release it,
        ``BoxNowMintClaims.holds_an_unresolved_parcel``):
        ``canceled_at_boxnow`` when BoxNow accepted the cancel, otherwise
        ``cancel_error``, and the parcel is also recorded under
        ``orphan_delivery_requests`` for ops to reconcile. The row stays
        CANCELED either way.
        """
        error = ""
        try:
            boxnow_client.BoxNowClient().cancel_parcel(parcel_id)
        except BoxNowError as exc:
            error = str(exc)
            logger.error(
                "create_shipment_for_order: BoxNow parcel_id=%s was created "
                "for canceled shipment=%s and could not be canceled at "
                "BoxNow: %s. Recorded as an orphan for ops review.",
                parcel_id,
                shipment_pk,
                exc,
            )

        with transaction.atomic():
            shipment = BoxNowShipment.objects.select_for_update().get(
                pk=shipment_pk
            )
            outcome = (
                {"cancel_error": error}
                if error
                else {"canceled_at_boxnow": timezone.now().isoformat()}
            )
            minted = [
                {**entry, **outcome}
                if entry.get("parcel_id") == parcel_id
                else entry
                for entry in shipment.metadata.get("minted_after_cancel", [])
            ]
            metadata = {**shipment.metadata, "minted_after_cancel": minted}
            if error:
                # A live parcel BoxNow still holds for a canceled shipment:
                # its entry has no ``canceled_at_boxnow``, so the delivery
                # stays locked until staff cancel it there and release the
                # lock (``BoxNowMintClaims.release_delivery_lock``).
                metadata["orphan_delivery_requests"] = [
                    *shipment.metadata.get("orphan_delivery_requests", []),
                    {
                        "delivery_request_id": delivery_request_id,
                        "parcel_id": parcel_id,
                        "minted_at": timezone.now().isoformat(),
                        "cancel_error": error,
                    },
                ]
            shipment.metadata = metadata
            shipment.save(update_fields=["metadata", "updated_at"])
        return shipment

    @classmethod
    def _take_over_existing_parcel(
        cls,
        order: Order,
        shipment_pk: int,
        *,
        payload: dict[str, Any],
        conflict: BoxNowAPIError,
    ) -> BoxNowShipment:
        """Answer a P410 on creation by taking over BoxNow's parcel.

        P410: "You are trying to create a delivery request for order ID
        that has already been created" (API Manual v7.2, §5, p. 21). The
        delivery request is looked up by ``orderNumber`` (§6.5.3, p. 45)
        and exactly one live ``new`` parcel is saved as this shipment's,
        as if the lost answer had arrived. The listing row carries no
        delivery-request id (partner-api-1.68.yaml, ``DeliveryRequest``),
        so ``delivery_request_id`` stays empty; only the id and the state
        are kept, because the row also carries the recipient's contact
        details.

        Anything else is the refusal it was: no parcel listed, only
        canceled ones (a re-issue under the same ``orderNumber``), one
        past ``new`` or several live ones raise the P410 with what the
        lookup found, for staff. A lookup that fails raises its own error
        (a ``BoxNowRetryableError`` lets the task try again). The claim
        from phase 1 is held until then and released on every failure.

        Every path that saves no parcel stamps the creation uncertain
        (#690): the P410 proves BoxNow holds a request under the
        ``orderNumber``, and a parcel the lookup does not list yet (a
        worker that died between the POST and phase 3 left no stamp of
        its own) must not let a cancel trust an empty lookup. One exception:
        when BoxNow lists nothing live and every parcel it lists is a
        canceled one this shipment recorded before "Create BoxNow parcel
        now" reset it (``metadata['previous_parcels']``), the conflict has
        that known cause (the documented reissue case) and is not stamped,
        or every reissue attempt would block a cancel of a shipment that
        was never created. A canceled parcel the shipment never recorded
        proves no such thing: something unknown used the ``orderNumber``.
        """
        try:
            listed = BoxNowParcels._parcels_at_boxnow(order.id)
        except BoxNowAPIError as exc:
            logger.warning(
                "create_shipment_for_order: BoxNow answered P410 for "
                "order=%s and the lookup by orderNumber failed: %s",
                order.id,
                exc,
                extra={"order_id": order.id, "boxnow_code": exc.code},
            )
            BoxNowMintClaims._release_mint_claim(
                shipment_pk,
                last_error=last_error_record(exc),
                outcome_uncertain=True,
            )
            raise
        except Exception:
            BoxNowMintClaims._release_mint_claim(
                shipment_pk, outcome_uncertain=True
            )
            raise

        live = [p for p in listed if p.state != BoxNowParcelState.CANCELED]
        match live:
            case [ListedParcel(parcel_id, BoxNowParcelState.NEW, False, terms)]:
                # BoxNow's parcel goes where the request that created it
                # said. A shipment changed since (staff picked another
                # locker, then dispatched again) must not show its new
                # terms on a parcel bound for the old ones.
                if differs := [
                    f"{field} {terms[field]} at BoxNow, {value} here"
                    for field, value in delivery_terms(payload).items()
                    if terms[field] != value
                ]:
                    cls._refuse_take_over(
                        order,
                        shipment_pk,
                        conflict=conflict,
                        reason=(
                            f"its parcel {parcel_id} was created for other "
                            f"terms than this shipment's ({'; '.join(differs)})"
                            ", so it is not taken over"
                        ),
                    )
            case _:
                found = (
                    ", ".join(
                        f"{parcel.parcel_id} ({parcel.state}"
                        + (
                            ", cancel requested"
                            if parcel.cancelation_requested
                            else ""
                        )
                        + ")"
                        for parcel in live
                    )
                    or "none that is not canceled"
                )
                cls._refuse_take_over(
                    order,
                    shipment_pk,
                    conflict=conflict,
                    reason=(
                        "it lists no single new parcel to take over (live "
                        f"parcels: {found})"
                    ),
                    outcome_uncertain=not BoxNowParcels._conflict_is_a_reissue(
                        shipment_pk, listed
                    ),
                )

        shipment = cls._persist_parcel(
            order,
            shipment_pk,
            delivery_request_id=None,
            parcel_id=parcel_id,
            record={
                "adopted_parcel": {
                    "parcel_id": parcel_id,
                    "state": BoxNowParcelState.NEW.value,
                    "adopted_at": timezone.now().isoformat(),
                },
                "create_request": audit_envelope(payload),
            },
        )
        logger.info(
            "create_shipment_for_order: BoxNow answered P410 for order=%s; "
            "took over its parcel_id=%s",
            order.id,
            parcel_id,
            extra={
                "order_id": order.id,
                "shipment_pk": shipment.pk,
                "carrier": "boxnow",
                "phase": "phase3_adopted",
                "parcel_id": parcel_id,
            },
        )
        return shipment

    @classmethod
    def _refuse_take_over(
        cls,
        order: Order,
        shipment_pk: int,
        *,
        conflict: BoxNowAPIError,
        reason: str,
        outcome_uncertain: bool = True,
    ) -> NoReturn:
        """Raise the P410 as the refusal it is, saying why; free the claim
        and, unless the conflict has a known cause, stamp the creation
        uncertain (see :meth:`_take_over_existing_parcel`)."""
        refusal = BoxNowAPIError(
            conflict.status_code,
            code=conflict.code,
            message=(
                f"{conflict.message} BoxNow already holds a delivery request "
                f"under orderNumber {boxnow_order_number(order.id)}, and {reason}."
            ),
            response_text=conflict.response_text,
        )
        logger.error(
            "create_shipment_for_order: %s",
            refusal,
            extra={"order_id": order.id, "boxnow_code": conflict.code},
        )
        BoxNowMintClaims._release_mint_claim(
            shipment_pk,
            last_error=last_error_record(refusal),
            outcome_uncertain=outcome_uncertain,
        )
        raise refusal from conflict
