"""The claim on a voucher request and what is known of its outcome."""

from __future__ import annotations

import logging
from typing import Any, NoReturn

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from emails import send
from order.models.history import OrderHistory
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from shipping.locks import lock_with_order
from shipping.voucher_requests import (
    keep_parcel_here,
    requested_by_itself,
    staff_refusal,
    without_parcel_here,
)
from shipping_acs import client as acs_client
from shipping_acs import voucher_hold
from shipping_acs.attention import needs_no_voucher, voucher_request_unknown
from shipping_acs.emails import VoucherRequestUnknown
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsBusyError,
    AcsError,
    AcsOutcomeUnknownError,
    AcsVoucherRequestUnknownError,
    AcsVoucherResolutionError,
)
from shipping_acs.models import AcsShipment
from shipping_acs.services.common import mint_claim_age, stale_claim_message
from tenant import celery as tenant_celery
from tenant.staff_actors import staff_id
lazy from shipping_acs.tasks import vouchers as voucher_tasks

logger = logging.getLogger(__name__)


class AcsMintClaims:
    """A voucher request's claim and what is known of its outcome: who is
    minting a shipment now, a request held by the voucher hold, and a
    request whose answer was lost (asked again or closed by staff)."""

    # How long another Celery worker waits before re-attempting after
    # picking up a shipment that another instance has already started
    # minting. Larger than the ACS HTTP timeout (15s) plus urllib3
    # retry budget so a healthy mint always wins; smaller than Celery's
    # task timeout so a crashed worker doesn't permanently strand a
    # shipment.
    #
    # Bumped 90 → 300 after stage order 682 (2026-04-29) leaked an
    # orphan voucher: the ACS round-trip exceeded 90s under load, a
    # second worker observed the expired claim and re-minted. 5 min
    # still recovers a crashed worker within one Celery task-timeout
    # window while giving healthy slow mints enough budget.
    _MINT_CLAIM_TTL_SECONDS = 300

    @staticmethod
    def request_is_open(shipment: AcsShipment) -> bool:
        """Whether a voucher request of *shipment* may have reached ACS and is
        not settled: its claim is out, or its outcome is unknown."""
        return (
            voucher_request_unknown(shipment)
            or (shipment.metadata or {}).get("mint_started_at") is not None
        )

    @staticmethod
    def _request_id(shipment: AcsShipment, claim: str | None) -> str:
        """A voucher request's identity for the store's voucher hold.

        Its mint claim is what tells one request for a shipment from the
        next; the claim is a timestamp, unique per shipment only, so the
        shipment goes with it.
        """
        return f"{shipment.pk}:{claim}"

    @staticmethod
    def _mark_voucher_request_held(shipment: AcsShipment) -> None:
        """Stamp a request the voucher hold kept from ACS, on a row the
        caller holds locked. The first stamp stays: it is how long the
        order has waited, and the order the held requests are sent in."""
        if shipment.voucher_request_held_at is None:
            shipment.voucher_request_held_at = timezone.now()
            shipment._change_reason = "Voucher request held: ACS is failing"
            shipment.save(update_fields=["voucher_request_held_at"])

    @staticmethod
    def _voucher_request_no_longer_held(
        shipment: AcsShipment, reason: str
    ) -> None:
        """Take a request out of the ones the sweep sends, on a row the
        caller holds locked: it no longer waits for ACS to answer again."""
        if shipment.voucher_request_held_at is not None:
            shipment.voucher_request_held_at = None
            shipment._change_reason = reason
            shipment.save(update_fields=["voucher_request_held_at"])

    @classmethod
    def _release_mint_claim(
        cls,
        shipment: AcsShipment,
        claim: str | None,
        *,
        held: bool | None = None,
    ) -> None:
        """Drop this request's own claim so a retry can proceed.

        Only ``claim``, the one this request took: when the row holds
        another request's (ours expired, staff requested again), that
        claim is the other request's and stays, or its on-time answer
        would look stale and be deleted at ACS.

        ``held`` settles the voucher hold's stamp in the same
        transaction: True for a request the hold kept from ACS, False
        for one ACS refused, that could not be built, or that something
        other than ACS answered while no hold is in force (it no longer
        waits for ACS). None leaves the stamp as it is: the request never
        reached ACS, or was answered by something that is not ACS while a
        hold is in force, so an order that was waiting still is. Like the
        claim, the
        stamp is this request's to settle only while the row holds its
        claim: once the claim was taken, a stamp on the row is a later
        request's (staff requested again and that one is held), and a
        stale answer must not take that order out of the sweep.

        Best effort — a failure here just means the next retry has to
        wait for the TTL to expire.
        """
        try:
            with transaction.atomic():
                # Full row fetch (no ``.only("metadata")``): see
                # ``_record_last_error`` for the rationale — the
                # deferred-field path raises ``KeyError: 'cod_amount'``
                # on save via django-money's descriptor + simple-history
                # snapshot. Latent bug verified against prod order 57
                # on 2026-05-15 where ``mint_started_at`` remained set
                # after a Phase 2 failure.
                fresh = AcsShipment.objects.select_for_update().get(
                    pk=shipment.pk
                )
                metadata = fresh.metadata or {}
                if metadata.get("mint_started_at") == claim:
                    metadata.pop("mint_started_at", None)
                    fresh.metadata = metadata
                    fresh.save(update_fields=["metadata"])
                    if held:
                        cls._mark_voucher_request_held(fresh)
                    elif held is False:
                        cls._voucher_request_no_longer_held(
                            fresh, "Held voucher request answered"
                        )
                elif metadata.get("mint_started_at") is not None:
                    logger.info(
                        "Not releasing another request's mint claim on "
                        "shipment=%s",
                        shipment.pk,
                        extra={
                            "shipment_pk": shipment.pk,
                            "carrier": "acs",
                            "phase": "phase2_stale_request_failed",
                        },
                    )
        except Exception:
            logger.warning(
                "Failed to release mint claim for shipment=%s — next retry "
                "will wait out the %ss TTL.",
                shipment.pk,
                cls._MINT_CLAIM_TTL_SECONDS,
                exc_info=True,
            )

    @classmethod
    def _claim_in_flight(
        cls, metadata: dict[str, Any] | None, key: str
    ) -> float | None:
        """Age in seconds of a live claim under ``key`` (inside its TTL),
        or ``None`` when no live claim is held."""
        age = mint_claim_age((metadata or {}).get(key))
        if age is not None and age < cls._MINT_CLAIM_TTL_SECONDS:
            return age
        return None

    @classmethod
    def _expired_claim_age(
        cls, order: Order, metadata: dict[str, Any]
    ) -> float | None:
        """Age in seconds of an expired mint claim, None without a claim.

        Raises :class:`AcsBusyError` while a claim is inside its TTL:
        another worker is minting, so Celery backs off instead of racing
        in.
        """
        age = mint_claim_age(metadata.get("mint_started_at"))
        if age is None:
            return None
        if age < cls._MINT_CLAIM_TTL_SECONDS:
            raise AcsBusyError(
                alias="ACS_Create_Voucher",
                error_message=(
                    f"Voucher mint already in progress for "
                    f"order={order.id} (started {age:.1f}s ago)."
                ),
            )
        return age

    @staticmethod
    def _claim_mint(
        order: Order, shipment: AcsShipment, metadata: dict[str, Any]
    ) -> None:
        """Stamp the mint claim and sync the COD amount, on a row the
        caller holds locked."""

        update_fields = ["metadata"]
        metadata["mint_started_at"] = timezone.now().isoformat()
        shipment.metadata = metadata

        # The contract is COD-only, so the carrier sets
        # ``charge_type=COD`` for every voucher regardless of how the
        # order was paid. Sync ``cod_amount`` to the order total
        # ONLY for true COD pay-ways — online-paid orders (Viva,
        # Stripe) must keep ``cod_amount=0`` or the courier will
        # collect at the door a second time.
        pay_way = getattr(order, "pay_way", None)
        # ``COURIER_CASH`` only — see AcsCarrier.supported_settlements.
        # A locker-terminal pay-way must not sync a cod_amount onto
        # an ACS voucher; the money is collected by BoxNow, not by
        # the ACS courier at the door.
        is_cod_payway = bool(
            pay_way
            and PaySettlement(pay_way.settlement) == PaySettlement.COURIER_CASH
        )
        cod_synced = (
            is_cod_payway
            and shipment.charge_type == AcsChargeType.COD
            and (not shipment.cod_amount or shipment.cod_amount.amount == 0)
            and order.amount_due
            and order.amount_due.amount > 0
        )
        if cod_synced:
            shipment.cod_amount = order.amount_due
            update_fields.extend(["cod_amount", "cod_amount_currency"])

        shipment.save(update_fields=update_fields)

    @staticmethod
    def _outcome_is_known(exc: Exception) -> bool:
        """Whether a failed ``ACS_Create_Voucher`` certainly made no voucher.

        Known: ACS refused it (``ACSExecution_HasError``, p. 3; an HTTP
        4xx) or it never reached ACS (a connection never made, the
        request cap, the 403/406 the manual describes as rejections,
        p. 1-2). Unknown: :class:`AcsOutcomeUnknownError`, and any
        exception the client does not classify, because it escaped after
        the request may have left.
        """
        if isinstance(exc, AcsOutcomeUnknownError):
            return False
        return isinstance(exc, AcsAPIError)

    @staticmethod
    def _set_voucher_request_unknown(shipment: AcsShipment) -> None:
        """Record the unknown outcome on a row the caller holds locked.

        The mint claim goes with it: the state, not a TTL, now keeps
        every caller from sending another voucher request. The claim's
        value (the ``mint_started_at`` stamp ``_claim_mint`` wrote) stays
        as ``metadata["unknown_request"]``: the identity of the request
        whose outcome is unknown, so a late answer can tell its own
        request's state from a later one's (Phase 3 of
        :meth:`create_voucher_for_order`). None when no claim was held.
        """
        metadata = shipment.metadata or {}
        claim = metadata.pop("mint_started_at", None)
        if claim:
            metadata["unknown_request"] = claim
        else:
            metadata.pop("unknown_request", None)
        shipment.metadata = metadata
        shipment.voucher_request_unknown_at = timezone.now()
        # Staff's to resolve from here, never the sweep's to send.
        shipment.voucher_request_held_at = None
        shipment._change_reason = "Voucher request outcome unknown"
        shipment.save(
            update_fields=[
                "voucher_request_unknown_at",
                "voucher_request_held_at",
                "metadata",
            ]
        )

    @staticmethod
    def _forget_voucher_request_unknown(shipment: AcsShipment) -> None:
        """End the unknown state on a row the caller holds locked and will
        save with ``voucher_request_unknown_at`` and ``metadata``."""
        shipment.voucher_request_unknown_at = None
        metadata = without_parcel_here(shipment.metadata)
        metadata.pop("unknown_request", None)
        shipment.metadata = metadata

    @classmethod
    def _voucher_request_lost(
        cls,
        order: Order,
        shipment: AcsShipment,
        exc: Exception,
        claim: str | None,
    ) -> NoReturn:
        """Turn a voucher request of unknown outcome into the shipment's
        durable state, tell staff once, and stop the caller.

        Only while the row still holds this request's own claim. When its
        claim was taken (it expired and was recorded as unknown), the row
        is left as it is: marking it unknown again would hang a later
        request's claim on it, or re-open a check staff closed. Then:

        * that check is still open for this request: nothing more to say;
        * staff already resolved it (adopted, closed, requested again):
          they looked in the portal before this request landed there, so
          a voucher it may have made is known to nobody. Staff are told
          once, through the same note and alert with wording for this
          case. The claim is kept in ``metadata["late_unknown_alerted"]``
          under the row lock, so a retry never alerts twice. That is the
          honest maximum: with no voucher number there is nothing to put
          on the dashboard's list of vouchers matching no order, and the
          shipment's own state is not this request's to change.
        """
        late_after_resolution = False
        with transaction.atomic():
            fresh = AcsShipment.objects.select_for_update().get(pk=shipment.pk)
            metadata = fresh.metadata or {}
            ours = metadata.get("mint_started_at") == claim
            entered = (
                ours
                and fresh.voucher_request_unknown_at is None
                and not fresh.voucher_no
            )
            if entered:
                cls._set_voucher_request_unknown(fresh)
            elif not ours:
                still_open = (
                    fresh.voucher_request_unknown_at is not None
                    and metadata.get("unknown_request") == claim
                )
                alerted = list(metadata.get("late_unknown_alerted") or [])
                if claim and not still_open and claim not in alerted:
                    late_after_resolution = True
                    metadata["late_unknown_alerted"] = [*alerted, claim]
                    fresh.metadata = metadata
                    fresh.save(update_fields=["metadata"])
        # ACS just lost an answer, whichever request's it was: the
        # store's further requests wait.
        voucher_hold.record_unknown_outcome(
            str(exc), cls._request_id(shipment, claim)
        )
        if late_after_resolution:
            cls._alert_voucher_request_unknown(
                order.id, str(exc), after_resolution=True
            )
        if not ours:
            logger.error(
                "create_voucher_for_order: a voucher request for order=%s "
                "whose claim was already taken ended with an unknown "
                "outcome; its state was already recorded, the shipment is "
                "left as it is. Error: %s",
                order.id,
                exc,
                extra={
                    "order_id": order.id,
                    "shipment_pk": shipment.pk,
                    "carrier": "acs",
                    "phase": "phase2_stale_request_lost",
                },
            )
            raise AcsVoucherRequestUnknownError(
                f"The voucher request for order {order.id} has an unknown "
                f"outcome: {exc}"
            ) from exc
        logger.error(
            "create_voucher_for_order: the voucher request for order=%s "
            "shipment=%s has an unknown outcome — ACS may hold a voucher; "
            "no new request until staff resolve it. Error: %s",
            order.id,
            shipment.pk,
            exc,
            extra={
                "order_id": order.id,
                "shipment_pk": shipment.pk,
                "carrier": "acs",
                "phase": "phase2_outcome_unknown",
            },
        )
        if entered:
            cls._alert_voucher_request_unknown(order.id, str(exc))
        raise AcsVoucherRequestUnknownError(
            f"The voucher request for order {order.id} has an unknown "
            f"outcome: {exc}"
        ) from exc

    @staticmethod
    def _alert_voucher_request_unknown(
        order_id: int, error: str, *, after_resolution: bool = False
    ) -> None:
        """Note the check on the order and email the store's operators.

        ``after_resolution``: a request sent before its check was
        resolved ended without an answer afterwards, so ACS may hold one
        more voucher that nothing records (see ``_voucher_request_lost``).
        Same channel, wording for that case.

        Best effort: neither failure may hide the state, which the
        dashboard counts whatever happens here.
        """
        try:
            order = Order.objects.filter(pk=order_id).first()
            if order is not None:
                OrderHistory.log_note(
                    order=order,
                    note=(
                        "A voucher request sent before the ACS voucher "
                        "check was resolved ended without an answer: "
                        f"{error.rstrip('.')}. ACS may hold one more "
                        "voucher for this order; check the ACS portal and "
                        "delete any voucher the order's ACS shipment does "
                        "not use."
                    )
                    if after_resolution
                    else (
                        f"ACS voucher request outcome unknown: {error.rstrip('.')}. ACS "
                        "may hold a voucher for this order, so none is "
                        "requested again. Check the ACS portal, then use "
                        "“Adopt ACS voucher” or “No voucher at ACS: request "
                        "again” on the order's ACS shipment."
                    ),
                )
        except Exception:
            logger.exception(
                "Could not note the unknown voucher request on order %s",
                order_id,
            )
        try:
            send.send_email(
                "ops.acs_voucher_request_unknown",
                VoucherRequestUnknown(
                    order_id=order_id,
                    error=error,
                    after_resolution=after_resolution,
                ),
            )
        except Exception:
            logger.exception(
                "Could not send the unknown voucher request alert for order %s",
                order_id,
            )

    @staticmethod
    def acs_answers_a_read() -> bool:
        """Whether ACS answers a read right now.

        ``ACS_Get_Pickup_Lists`` for today (manual, April 2026, p. 15-16):
        it writes nothing at ACS, needs no voucher of ours and is an alias
        the store's key already calls. Every alias is one URL, so an
        answer shows the endpoint, the key and the dispatcher work; it
        cannot show that ``ACS_Create_Voucher`` does, which is why the
        voucher hold then sends one request first.

        A day with no pickup list is an answer too, not an
        ``ACSExecution_HasError``: read from production on 2026-11-10
        (the real store, read only), the call returned OK with an empty
        list for that day, the day before, a Sunday and a date in the
        future. So a healthy ACS is never kept held by an empty day.
        """
        try:
            acs_client.AcsClient().get_pickup_lists(
                pickup_date=timezone.localdate().isoformat()
            )
        except AcsError as exc:
            logger.warning("ACS did not answer a read: %s", exc)
            return False
        return True

    @staticmethod
    def _require_voucher_request_unknown(
        shipment: AcsShipment, *, order_needs_a_voucher: bool
    ) -> None:
        """Refuse unless the shipment's voucher request has an unknown
        outcome and the order needs a voucher (adopt, request again) or
        no longer needs one (close); the order is ``shipment.order``. One
        whose parcel goes some other way can still have the lost voucher, and
        can be closed."""

        if shipment.voucher_no or shipment.voucher_request_unknown_at is None:
            raise AcsVoucherResolutionError(
                gettext(
                    "Only a shipment whose voucher request has an unknown "
                    "outcome can be resolved this way."
                )
            )
        if order_needs_a_voucher and needs_no_voucher(shipment):
            raise AcsVoucherResolutionError(
                gettext(
                    "Order #%(order)s no longer needs a voucher (the order is "
                    "deleted, or it or its shipment is canceled). Use “No voucher needed: "
                    "close”; if ACS holds the lost voucher, delete it there."
                )
                % {"order": shipment.order_id}
            )
        if (
            not order_needs_a_voucher
            and not needs_no_voucher(shipment)
            and requested_by_itself(shipment.order)
        ):
            raise AcsVoucherResolutionError(
                gettext(
                    "Order #%(order)s still needs its voucher: adopt the one "
                    "ACS holds, or request again."
                )
                % {"order": shipment.order_id}
            )

    @classmethod
    def _record_expired_claims(cls) -> None:
        """Turn every mint claim past its TTL into the unknown state.

        A claim older than its TTL with no voucher means a request that
        may still be waiting on ACS (or a worker that stopped after
        sending it). Its answer could be any voucher ACS names, so before
        a voucher is judged unrecognised or deleted it becomes a waiting
        order, alerted once, exactly as the next mint attempt would make
        it.
        """
        stamps = AcsShipment.objects.filter(
            voucher_no__isnull=True, metadata__has_key="mint_started_at"
        ).values_list("pk", "metadata__mint_started_at")
        for pk, stamp in stamps:
            age = mint_claim_age(stamp)
            if age is None or age < cls._MINT_CLAIM_TTL_SECONDS:
                continue
            with transaction.atomic():
                fresh = AcsShipment.objects.select_for_update().get(pk=pk)
                age = mint_claim_age(
                    (fresh.metadata or {}).get("mint_started_at")
                )
                entered = (
                    age is not None
                    and age >= cls._MINT_CLAIM_TTL_SECONDS
                    and not fresh.voucher_no
                    and fresh.voucher_request_unknown_at is None
                )
                if entered:
                    cls._set_voucher_request_unknown(fresh)
            if entered and age is not None:
                cls._alert_voucher_request_unknown(
                    fresh.order_id, stale_claim_message(age)
                )

    @classmethod
    def _mint_in_flight(cls) -> bool:
        """Whether a voucher request of this store may be between its POST
        and its save: a mint claim younger than its TTL.

        ACS can name such a voucher on a refused pickup list before the
        mint has stored its number, so until the claim ends a number ACS
        names cannot be called unrecognised, nor deleted.
        """
        stamps = AcsShipment.objects.filter(
            voucher_no__isnull=True, metadata__has_key="mint_started_at"
        ).values_list("metadata__mint_started_at", flat=True)
        return any(
            age is not None and age < cls._MINT_CLAIM_TTL_SECONDS
            for age in map(mint_claim_age, stamps)
        )

    @classmethod
    def request_voucher_again(
        cls,
        shipment: AcsShipment,
        *,
        user: Any,
        note: str,
        parcel_here: bool,
    ) -> None:
        """Staff checked ACS and found no voucher: request one again.

        Clears the unknown outcome and queues the mint task once, after
        the commit; the mint takes a fresh claim as usual. *parcel_here* is
        their word on the parcel of a shipped order
        (``shipping.voucher_requests``).
        """

        with transaction.atomic():
            fresh = lock_with_order(AcsShipment.objects.filter(pk=shipment.pk))
            cls._require_voucher_request_unknown(
                fresh, order_needs_a_voucher=True
            )
            if refusal := staff_refusal(fresh.order, parcel_here=parcel_here):
                raise AcsVoucherResolutionError(str(refusal))
            cls._forget_voucher_request_unknown(fresh)
            # The staff note goes on the order note only: the history
            # column is short and the staging anonymiser keeps its text
            # (``Kind.TEXT``), while a note's ``note`` key is replaced.
            fresh._change_reason = "Voucher requested again by staff"
            fresh.save(update_fields=["voucher_request_unknown_at", "metadata"])
            keep_parcel_here(fresh)
            OrderHistory.log_note(
                order=fresh.order,
                note=(
                    "Staff found no ACS voucher for the voucher request of "
                    f"unknown outcome and requested a new one: {note}"
                ),
            )
            tenant_celery.dispatch_on_commit(
                voucher_tasks.create_acs_voucher_for_order, [fresh.order_id]
            )
        logger.info(
            "request_voucher_again: shipment=%s order=%s by staff=%s",
            fresh.pk,
            fresh.order_id,
            staff_id(user),
        )

    @classmethod
    def close_voucher_request(
        cls, shipment: AcsShipment, *, user: Any, note: str
    ) -> None:
        """End a voucher request of unknown outcome for an order that no
        longer needs a voucher (the shipment retired, the order canceled
        or refunded, or already sent), without minting anything.

        ACS may still hold the lost voucher, so the note says what staff
        did about it (deleted in the ACS portal, found nothing, ...); it
        is kept on the shipment's history and the order.
        """

        if not note.strip():
            raise AcsVoucherResolutionError(
                gettext("Write what you checked at ACS.")
            )
        with transaction.atomic():
            fresh = lock_with_order(AcsShipment.objects.filter(pk=shipment.pk))
            cls._require_voucher_request_unknown(
                fresh, order_needs_a_voucher=False
            )
            cls._forget_voucher_request_unknown(fresh)
            # The note goes on the order note only (see request_voucher_again).
            fresh._change_reason = "Voucher check closed: no voucher needed"
            fresh.save(update_fields=["voucher_request_unknown_at", "metadata"])
            OrderHistory.log_note(
                order=fresh.order,
                note=(
                    "Voucher request of unknown outcome closed by staff; the "
                    f"order needs no voucher: {note.strip()}"
                ),
            )
        logger.info(
            "close_voucher_request: shipment=%s order=%s by staff=%s",
            fresh.pk,
            fresh.order_id,
            staff_id(user),
        )
