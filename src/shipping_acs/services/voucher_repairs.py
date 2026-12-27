"""Cancelling, resetting, adopting and replacing a shipment's voucher."""

from __future__ import annotations

import logging
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.translation import gettext

from order.models.history import OrderHistory
from shipping.locks import lock_with_order
from shipping_acs import client as acs_client
from shipping_acs.attention import (
    needs_no_voucher,
    needs_no_voucher_q,
    voucher_request_unknown_q,
    voucher_requests_waiting,
)
from shipping_acs.client import TRACKING_SUMMARY_ALIAS
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsBusyError,
    AcsRetryableError,
    AcsVoucherRequestUnknownError,
    AcsVoucherResolutionError,
)
from shipping_acs.models import AcsApiCall, AcsShipment, AcsUnrecognisedVoucher
from shipping_acs.models.unrecognised_voucher import (
    AcsUnrecognisedVoucherResolution,
    AcsUnrecognisedVoucherSource,
)
from shipping_acs.services.common import (
    comparable,
    mint_claim_age,
    recipient_name,
    stale_claim_message,
    voucher_pickup_date,
)
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.services.order_status import AcsOrderStatus
from shipping_acs.services.unrecognised import AcsUnrecognisedVouchers
from tenant.staff_actors import staff_id

logger = logging.getLogger(__name__)


class AcsVoucherRepairs:
    """Changing a shipment's voucher after the fact: cancel it, reset the
    shipment for a new one, adopt a voucher made at ACS, or replace it."""

    @staticmethod
    def can_cancel_voucher(shipment: AcsShipment) -> bool:
        """Whether ACS would still accept a cancel of this voucher.

        Local data only. Once the voucher is on an issued pickup list it
        is immutable at ACS (``ACS_Delete_Voucher`` refuses it); an
        already CANCELED voucher has nothing left to refuse. This is the
        one rule :meth:`cancel_voucher` enforces before it calls ACS and
        the order's ``canBeCanceled`` flag reads.
        """
        return (
            shipment.shipment_state == AcsShipmentState.CANCELED
            or shipment.pickup_list_id is None
        )

    @classmethod
    def cancel_voucher(
        cls,
        shipment: AcsShipment,
        *,
        reason: str = "",
    ) -> None:
        """Cancel a voucher when allowed by ACS rules.

        Three-phase design — mirrors create_voucher_for_order — so the
        ACS API call is never made while a Postgres transaction is open.
        With ``idle_in_transaction_session_timeout`` a slow ACS response
        would otherwise roll back the transaction AFTER ACS already
        cancelled the voucher, leaving local state inconsistent. That
        only holds with no transaction open around this call: an order
        cancel asks after its own has committed
        (``ShipmentCancellation.cancel_attached_shipment``).

        It locks the shipment alone and never writes the order
        (``shipping.locks``).

        Per PDF: ``ACS_Delete_Voucher`` only succeeds for vouchers not
        yet finalised in a pickup list — once issued, the voucher is
        immutable. Caller (admin endpoint) must pass a fresh row.
        """
        # ----- Phase 1: claim the row + guard against double-cancel -----
        with transaction.atomic():
            shipment = AcsShipment.objects.select_for_update().get(
                pk=shipment.pk
            )

            if shipment.shipment_state == AcsShipmentState.CANCELED:
                return  # idempotent

            if not cls.can_cancel_voucher(shipment):
                raise AcsAPIError(
                    alias="ACS_Delete_Voucher",
                    error_message=(
                        "Cannot cancel a voucher that is already in a "
                        "pickup list — contact ACS support to issue a "
                        "manual return instead."
                    ),
                )

            if not shipment.voucher_no:
                # Nothing to cancel on ACS side — mark locally and exit.
                shipment.shipment_state = AcsShipmentState.CANCELED
                shipment.cancel_requested_at = timezone.now()
                shipment.save(
                    update_fields=["shipment_state", "cancel_requested_at"]
                )
                return

            # Stamp cancel_started_at so a concurrent caller can detect an
            # in-progress cancel (same TTL as mint_started_at).
            metadata = shipment.metadata or {}
            age = AcsMintClaims._claim_in_flight(metadata, "cancel_started_at")
            if age is not None:
                raise AcsBusyError(
                    alias="ACS_Delete_Voucher",
                    error_message=(
                        f"Voucher cancel already in progress for "
                        f"shipment={shipment.pk} (started {age:.1f}s ago)."
                    ),
                )

            metadata["cancel_started_at"] = timezone.now().isoformat()
            shipment.metadata = metadata
            shipment.save(update_fields=["metadata"])

        voucher_no = shipment.voucher_no

        # ----- Phase 2: API call (no DB lock, no open transaction) -----
        try:
            acs_client.AcsClient().delete_voucher(voucher_no)
        except Exception:
            # Release the claim so a retry can proceed without waiting out TTL.
            try:
                with transaction.atomic():
                    # Full row fetch (no ``.only("metadata")``): see
                    # ``_record_last_error`` for the rationale — the
                    # deferred-field path raises ``KeyError: 'cod_amount'``
                    # via django-money's descriptor inside simple-history's
                    # post-save snapshot, and the bare ``except`` below
                    # would swallow it as "failed to release cancel claim",
                    # leaving the claim set so every retry for the next
                    # ``_MINT_CLAIM_TTL_SECONDS`` raised AcsRetryableError
                    # instead of re-attempting the cancel.
                    fresh = AcsShipment.objects.select_for_update().get(
                        pk=shipment.pk
                    )
                    m = fresh.metadata or {}
                    m.pop("cancel_started_at", None)
                    fresh.metadata = m
                    fresh.save(update_fields=["metadata"])
            except Exception:
                logger.exception(
                    "cancel_voucher: failed to release cancel claim for "
                    "shipment=%s — retries will wait out the %ss TTL.",
                    shipment.pk,
                    AcsMintClaims._MINT_CLAIM_TTL_SECONDS,
                )
            raise

        # ----- Phase 3: persist (fresh atomic, brief lock) -----
        with transaction.atomic():
            shipment = AcsShipment.objects.select_for_update().get(
                pk=shipment.pk
            )
            metadata = shipment.metadata or {}
            metadata.pop("cancel_started_at", None)
            metadata["cancel_reason"] = reason
            shipment.shipment_state = AcsShipmentState.CANCELED
            shipment.cancel_requested_at = timezone.now()
            shipment.metadata = metadata
            # ``updated_at`` too: the erasure sweep reads a write to the
            # row by it (``AcsCarrier.orders_written_since``).
            shipment.save(
                update_fields=[
                    "shipment_state",
                    "cancel_requested_at",
                    "metadata",
                    "updated_at",
                ]
            )

    @classmethod
    def reset_shipment_for_remint(cls, shipment: AcsShipment) -> None:
        """Clear a CANCELED shipment's voucher so a fresh one can mint.

        ACS cancellation (``ACS_Delete_Voucher``) leaves ``voucher_no``
        set and the state CANCELED, and ``create_voucher_for_order``
        short-circuits on any non-empty ``voucher_no`` — so a
        cancelled-before-pickup order could never be re-shipped (a
        one-way dead end). Per the ACS Web Services docs a deleted
        voucher can be freely re-created ("if vouchers need to be
        reissued ... delete these vouchers, and then run again the pickup
        list" — acscourier.net), and ``Reference_Key1`` is a plain
        reference, not a unique key. This preserves the old voucher
        number in metadata history, clears ``voucher_no``, and resets the
        state to PENDING_CREATION; the normal mint path then issues a
        fresh voucher.

        Refuses unless the shipment is CANCELED and not already in a
        pickup list (an issued manifest is immutable).

        Also refuses while a voucher request is in flight (a mint claim
        younger than its TTL: the shipment was canceled while the request
        was out). Before #634 the reset dropped that claim, the request's
        answer was saved and the re-mint stopped at it; after #634 such an
        answer is stale and deleted at ACS, so if ACS then refused the
        re-mint the order would be left with no voucher. Waiting for the
        claim keeps the answer and never makes a second voucher. An
        expired claim becomes the unknown state (alerted), as any later
        mint would make it; that state is committed and the reset itself
        is refused with :class:`AcsVoucherRequestUnknownError`, so no
        re-mint is queued. Staff resolve it from the shipment.
        """
        with transaction.atomic():
            shipment = AcsShipment.objects.select_for_update().get(
                pk=shipment.pk
            )
            if shipment.shipment_state != AcsShipmentState.CANCELED:
                raise AcsAPIError(
                    alias="reset_for_remint",
                    error_message=(
                        "Only a CANCELED shipment can be reset for re-mint "
                        f"(shipment={shipment.pk} is "
                        f"{shipment.shipment_state})."
                    ),
                )
            if shipment.pickup_list_id is not None:
                raise AcsAPIError(
                    alias="reset_for_remint",
                    error_message=(
                        "Cannot reset a shipment already finalised in a "
                        "pickup list."
                    ),
                )
            # A mint may be out for this shipment (it was canceled while
            # the request was in flight). Dropping a live claim would make
            # that request's good answer stale (deleted at ACS in Phase 3),
            # and if ACS then refused the re-mint the order would have no
            # voucher; keeping it and re-minting would make two. So: wait
            # for a live claim to end, and an expired one is what any
            # later mint would make of it, an unknown outcome.
            claim_age = mint_claim_age(
                (shipment.metadata or {}).get("mint_started_at")
            )
            if (
                claim_age is not None
                and claim_age < AcsMintClaims._MINT_CLAIM_TTL_SECONDS
            ):
                raise AcsAPIError(
                    alias="reset_for_remint",
                    error_message=(
                        "A voucher request for this shipment is in progress; "
                        "try again in a few minutes."
                    ),
                )
            # The claim expired with no voucher: the request may have
            # reached ACS. Record that (it is true whatever the reset
            # does), then refuse: resetting would let a re-mint be queued
            # that the mint refuses at once, while staff are told one is
            # under way.
            became_unknown = claim_age is not None and not shipment.voucher_no
            if became_unknown:
                AcsMintClaims._set_voucher_request_unknown(shipment)
            else:
                cls._reset_locked(shipment)
        # Outside the atomic block, so the refusal below cannot roll the
        # recorded state back; alerted once, like every entry into it.
        if became_unknown:
            message = stale_claim_message(claim_age or 0.0)
            AcsMintClaims._alert_voucher_request_unknown(
                shipment.order_id, message
            )
            raise AcsVoucherRequestUnknownError(message)

    @staticmethod
    def _reset_locked(shipment: AcsShipment) -> None:
        """The reset itself, on a row the caller holds locked."""
        metadata = shipment.metadata or {}
        if shipment.voucher_no:
            metadata.setdefault("previous_vouchers", []).append(
                shipment.voucher_no
            )
        metadata.pop("mint_started_at", None)
        metadata.pop("cancel_started_at", None)

        previous_voucher = shipment.voucher_no
        # A real voucher ended any earlier request of unknown outcome,
        # so a flag left beside it is stale and would refuse every
        # mint. Without a voucher the flag stays: the shipment was
        # canceled before staff resolved the lost request, ACS may
        # still hold that voucher, and both resolutions (adopt,
        # request again) remain open.
        if previous_voucher:
            AcsMintClaims._forget_voucher_request_unknown(shipment)
        shipment.voucher_no = None
        shipment.shipment_state = AcsShipmentState.PENDING_CREATION
        shipment.cancel_requested_at = None
        shipment.metadata = metadata
        shipment._change_reason = "Reset for re-mint via admin"
        shipment.save(
            update_fields=[
                "voucher_no",
                "voucher_request_unknown_at",
                "shipment_state",
                "cancel_requested_at",
                "metadata",
            ]
        )
        logger.info(
            "reset_shipment_for_remint: shipment=%s (order=%s) reset "
            "PENDING_CREATION; previous voucher %s archived to "
            "metadata.previous_vouchers — ready to re-mint",
            shipment.pk,
            shipment.order_id,
            previous_voucher,
        )

    @staticmethod
    def _voucher_held_by_a_shipment(
        voucher_no: str, *, other_than: int | None = None
    ) -> bool:
        """Whether a shipment carries the number: as its voucher, a child
        of it, a voucher it had before a re-mint or portal replace, or a
        duplicate its own mint made (``metadata`` keys of
        ``create_voucher_for_order``, ``reset_shipment_for_remint`` and
        ``replace_voucher``)."""
        held = (
            Q(voucher_no=voucher_no)
            | Q(metadata__multipart_vouchers__contains=[voucher_no])
            | Q(metadata__previous_vouchers__contains=[voucher_no])
            | Q(metadata__orphan_vouchers__contains=[voucher_no])
            | Q(
                metadata__replaced_vouchers__contains=[
                    {"voucher_no": voucher_no}
                ]
            )
            | Q(
                metadata__replaced_vouchers__contains=[
                    {"multipart_vouchers": [voucher_no]}
                ]
            )
        )
        return AcsShipment.objects.filter(held).exclude(pk=other_than).exists()

    @staticmethod
    def _duplicate_voucher_error(voucher_no: str) -> AcsVoucherResolutionError:
        return AcsVoucherResolutionError(
            gettext("Voucher %(voucher)s already belongs to another shipment.")
            % {"voucher": voucher_no}
        )

    @classmethod
    def _refuse_a_voucher_held_elsewhere(
        cls, voucher_no: str, shipment_pk: int
    ) -> None:
        if cls._voucher_held_by_a_shipment(voucher_no, other_than=shipment_pk):
            raise cls._duplicate_voucher_error(voucher_no)

    @staticmethod
    def _fetch_multipart_vouchers(
        client: acs_client.AcsClient,
        voucher_no: str,
        *,
        item_quantity: int,
    ) -> list[str]:
        """Fetch multipart child vouchers when ``item_quantity > 1``."""
        if item_quantity <= 1:
            return []
        try:
            return client.get_multipart_vouchers(voucher_no)
        except AcsAPIError as exc:
            logger.warning(
                "ACS_Get_Multipart_Vouchers failed for voucher %s: %s",
                voucher_no,
                exc,
            )
            return []

    @staticmethod
    def _recipient_sent(shipment: AcsShipment) -> str:
        """The ``Recipient_Name`` the lost request carried.

        The order's name may be edited after the request; ACS holds what
        was sent. Read from the request recorded with the failure
        (``metadata["last_error"]``), else from the call history
        (``AcsApiCall``), else, when the request was never recorded (a
        worker that stopped mid-request), from the order as it is. A name
        edited since then therefore fails the comparison and asks for a
        hand confirmation; it never turns into an automatic yes on its
        own.
        """

        recorded = ((shipment.metadata or {}).get("last_error") or {}).get(
            "request_params"
        ) or {}
        if recorded.get("Recipient_Name"):
            return str(recorded["Recipient_Name"])
        call = (
            AcsApiCall.objects.filter(
                alias="ACS_Create_Voucher", order_id=shipment.order_id
            )
            .order_by("-created_at", "-id")
            .first()
        )
        sent = ((call.request_params if call else None) or {}).get(
            "Recipient_Name"
        )
        return str(sent) if sent else recipient_name(shipment.order)

    @classmethod
    def _confirm_voucher_at_acs(
        cls,
        client: acs_client.AcsClient,
        shipment: AcsShipment,
        voucher_no: str,
        *,
        confirmed_by_hand: str,
        same_recipient_candidates: QuerySet[AcsShipment],
    ) -> str:
        """Which answer confirms that the voucher is this order's.

        First ACS must hold the voucher for the store: a row from
        ``ACS_Trackingsummary`` (manual, April 2026, p. 18-19), or an
        open row ACS named on a refused pickup list (p. 14). One
        exception: a number recorded on THIS shipment as our own unused
        voucher that ACS refused to delete. Our own record is then the
        evidence, and a hand confirmation is still required. Nothing
        else overrides it.

        Then it must be this order's, and the only automatic yes is the
        summary's ``recipient`` equal to the ``Recipient_Name`` the lost
        request sent (:meth:`_recipient_sent`), without accents, case or
        extra spaces, when no other shipment in
        ``same_recipient_candidates`` sent the same name (two orders for
        one person: the name cannot tell them apart). The manual
        documents no format for ``recipient``: its example response is
        "ενδεικτικό" and every personal value in it is masked
        (``"recipient": "XXXXXXXXXX"``, like the request's own
        credentials). Everything else (a different or masked name, a
        summary without a recipient, a voucher known only from a refused
        pickup list, which says nothing of WHICH order, or a name another
        candidate order shares) needs a staff member's written
        confirmation (``confirmed_by_hand``), recorded on the order.
        """
        try:
            summary = client.tracking_summary(voucher_no)
        except AcsRetryableError:
            raise
        except AcsAPIError:
            summary = {}
        # Only ACS naming it is evidence; a row we recorded because ACS
        # refused our own delete says nothing about what ACS holds.
        named_by_acs = AcsUnrecognisedVoucher.objects.filter(
            voucher_no=voucher_no,
            resolved_at__isnull=True,
            source=AcsUnrecognisedVoucherSource.PICKUP_LIST,
        ).exists()
        # Our own unused voucher from THIS shipment that ACS would not
        # delete: our record says ACS holds it even when its tracking
        # summary has nothing, but nothing compares its recipient, so
        # staff confirm it by hand. For any other number the refusal
        # below stands.
        our_undeletable = AcsUnrecognisedVoucher.objects.filter(
            voucher_no=voucher_no,
            resolved_at__isnull=True,
            source=AcsUnrecognisedVoucherSource.REFUSED_DELETE,
            duplicate_of=shipment,
        ).exists()
        if not summary and our_undeletable:
            if confirmed_by_hand.strip():
                return "staff"
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s is our own unused voucher for this "
                    "order that ACS would not delete, and ACS's tracking "
                    "has nothing to compare. If the ACS portal shows it for "
                    "this order, try again and write how you confirmed it."
                )
                % {"voucher": voucher_no}
            )
        if not summary and not named_by_acs:
            raise AcsVoucherResolutionError(
                gettext(
                    "ACS does not report voucher %(voucher)s for this store. "
                    "Check the number in the ACS portal."
                )
                % {"voucher": voucher_no}
            )
        if confirmed_by_hand.strip():
            return "staff"

        reported = str((summary or {}).get("recipient") or "")
        sent = comparable(cls._recipient_sent(shipment))
        if not reported:
            raise AcsVoucherResolutionError(
                gettext(
                    "ACS gives no recipient for voucher %(voucher)s, so "
                    "nothing ties it to this order. If you checked in the "
                    "ACS portal that it is this order's parcel, try again "
                    "and write how you confirmed it."
                )
                % {"voucher": voucher_no}
            )
        if comparable(reported) != sent:
            raise AcsVoucherResolutionError(
                gettext(
                    "ACS reports voucher %(voucher)s for “%(recipient)s”, "
                    "which does not match the recipient the voucher request "
                    "sent. If you checked in the ACS portal that it is this "
                    "order's parcel, try again and write how you confirmed "
                    "it."
                )
                % {"voucher": voucher_no, "recipient": reported}
            )
        twins = sorted(
            other.order_id
            for other in same_recipient_candidates.exclude(
                pk=shipment.pk
            ).select_related("order")
            if comparable(cls._recipient_sent(other)) == sent
        )
        if twins:
            raise AcsVoucherResolutionError(
                gettext(
                    "Order %(orders)s also has a shipment for the same "
                    "recipient, so the name cannot tell which order voucher "
                    "%(voucher)s is for. If you checked in the ACS portal "
                    "that it is this order's parcel, try again and write how "
                    "you confirmed it."
                )
                % {
                    "voucher": voucher_no,
                    "orders": ", ".join(f"#{n}" for n in twins),
                }
            )
        return TRACKING_SUMMARY_ALIAS

    @classmethod
    def adopt_voucher(
        cls,
        shipment: AcsShipment,
        voucher_no: str,
        *,
        user: Any,
        confirmed_by_hand: str = "",
    ) -> AcsShipment:
        """Give a shipment the voucher ACS made for its lost request.

        Staff found the voucher in the ACS portal. The number must belong
        to no other shipment, and it must be confirmed as this order's
        (:meth:`_confirm_voucher_at_acs`: by ACS, or by staff by hand). No second voucher request is
        sent. Every check is repeated under the shipment's row lock, and
        a concurrent adopt of the same number is answered with the same
        refusal, never an ``IntegrityError``.
        """

        voucher_no = voucher_no.strip()
        current = AcsShipment.objects.select_related("order").get(
            pk=shipment.pk
        )
        AcsMintClaims._require_voucher_request_unknown(
            current, order_needs_a_voucher=True
        )
        cls._refuse_a_voucher_held_elsewhere(voucher_no, current.pk)

        client = acs_client.AcsClient()
        confirmed_by = cls._confirm_voucher_at_acs(
            client,
            current,
            voucher_no,
            confirmed_by_hand=confirmed_by_hand,
            same_recipient_candidates=voucher_requests_waiting(),
        )

        children = cls._fetch_multipart_vouchers(
            client, voucher_no, item_quantity=current.item_quantity
        )

        try:
            with transaction.atomic():
                fresh = lock_with_order(
                    AcsShipment.objects.filter(pk=shipment.pk)
                )
                AcsMintClaims._require_voucher_request_unknown(
                    fresh, order_needs_a_voucher=True
                )
                cls._refuse_a_voucher_held_elsewhere(voucher_no, fresh.pk)
                metadata = fresh.metadata or {}
                metadata.pop("last_error", None)
                metadata["multipart_vouchers"] = children
                metadata["adopted_voucher"] = {
                    "voucher_no": voucher_no,
                    "adopted_at": timezone.now().isoformat(),
                    "adopted_by_id": staff_id(user),
                    "confirmed_by": confirmed_by,
                }
                fresh.voucher_no = voucher_no
                fresh.shipment_state = AcsShipmentState.NEW
                fresh.metadata = metadata
                AcsMintClaims._forget_voucher_request_unknown(fresh)
                fresh._change_reason = (
                    f"Voucher {voucher_no} adopted after a voucher request "
                    "of unknown outcome"
                )
                fresh.save(
                    update_fields=[
                        "voucher_no",
                        "shipment_state",
                        "voucher_request_unknown_at",
                        "metadata",
                    ]
                )
                AcsUnrecognisedVouchers._settle_unrecognised_vouchers(
                    [voucher_no, *children],
                    AcsUnrecognisedVoucherResolution.ADOPTED,
                    shipment=fresh,
                    user=user,
                )
                order = fresh.order
                OrderHistory.log_note(
                    order=order,
                    note=(
                        f"ACS voucher {voucher_no} adopted by staff for the "
                        "voucher request of unknown outcome; no new voucher "
                        "was requested."
                        + (
                            f" Confirmed by hand: {confirmed_by_hand.strip()}"
                            if confirmed_by == "staff"
                            else ""
                        )
                    ),
                )
                order.add_tracking_info(voucher_no, "acs")
        except IntegrityError as exc:
            # Another shipment saved the number after the check above
            # (``voucher_no`` is unique).
            raise cls._duplicate_voucher_error(voucher_no) from exc

        AcsOrderStatus._advance_pending_order_to_processing(order)
        return fresh

    @classmethod
    def _require_replaceable_voucher(
        cls, shipment: AcsShipment, voucher_no: str
    ) -> None:
        """Refuse unless ``shipment`` holds a replaceable voucher and
        ``voucher_no`` can replace it."""

        if not voucher_no:
            raise AcsVoucherResolutionError(
                gettext("Enter the portal voucher number.")
            )
        if not shipment.voucher_no:
            raise AcsVoucherResolutionError(
                gettext(
                    "This shipment has no voucher to replace yet. Wait for "
                    "the voucher to be issued, or use “Adopt ACS voucher” if "
                    "its voucher request has an unknown outcome."
                )
            )
        if shipment.shipment_state == AcsShipmentState.CANCELED:
            raise AcsVoucherResolutionError(
                gettext(
                    "This shipment is canceled, so its voucher cannot be "
                    "replaced. Use “Issue ACS voucher now” if the order still "
                    "needs a voucher."
                )
            )
        if not cls.can_cancel_voucher(shipment):
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s is already on a pickup list, so ACS "
                    "can no longer delete it. Contact ACS support if the "
                    "parcel left under another voucher."
                )
                % {"voucher": shipment.voucher_no}
            )
        if (
            shipment.shipment_state != AcsShipmentState.NEW
            or shipment.last_event_at is not None
        ):
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s has already moved at ACS, so it "
                    "cannot be replaced. Contact ACS support if the parcel "
                    "left under another voucher."
                )
                % {"voucher": shipment.voucher_no}
            )
        if needs_no_voucher(shipment):
            raise AcsVoucherResolutionError(
                gettext(
                    "Order #%(order)s no longer needs a voucher (the order "
                    "is deleted, canceled or refunded). Cancel the existing "
                    "voucher "
                    "instead."
                )
                % {"order": shipment.order_id}
            )
        if (
            AcsMintClaims._claim_in_flight(shipment.metadata, "mint_started_at")
            is not None
            or AcsMintClaims._claim_in_flight(
                shipment.metadata, "cancel_started_at"
            )
            is not None
        ):
            raise AcsVoucherResolutionError(
                gettext(
                    "A voucher request or cancellation for this shipment is "
                    "already in progress. Try again in a few minutes."
                )
            )
        if voucher_no == shipment.voucher_no:
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s is already on this shipment. Enter "
                    "the portal voucher number instead."
                )
                % {"voucher": voucher_no}
            )
        metadata = shipment.metadata or {}
        retired: set[str] = {
            str(n) for n in (metadata.get("orphan_vouchers") or []) if n
        }
        for record in metadata.get("replaced_vouchers") or []:
            if not isinstance(record, dict):
                continue
            if record.get("voucher_no"):
                retired.add(str(record["voucher_no"]))
            for child in record.get("multipart_vouchers") or []:
                if child:
                    retired.add(str(child))
        if voucher_no in retired:
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s was already retired from this "
                    "shipment and cannot be used again."
                )
                % {"voucher": voucher_no}
            )
        cls._refuse_a_voucher_held_elsewhere(voucher_no, shipment.pk)

    @classmethod
    def replace_voucher(
        cls,
        shipment: AcsShipment,
        voucher_no: str,
        *,
        user: Any,
        confirmed_by_hand: str = "",
    ) -> AcsShipment:
        """Replace a shipment's unused voucher with one staff made in the ACS
        portal.

        Allowed only while our own voucher is unused (state is ``NEW``, no
        tracking movement yet, not on a pickup list, order still needs a
        voucher, no mint or cancel claim in flight). Every check runs before
        any ACS call and again under :func:`lock_with_order`, which also
        refuses if ``voucher_no`` changed between the two phases. The swap
        commits first with our replaced number recorded on
        ``metadata["orphan_vouchers"]`` and appended to
        ``metadata["replaced_vouchers"]``, resetting the poll schedule and
        ``stale_alert_sent`` so the portal voucher starts fresh, and updating
        the order's tracking number and note in the same transaction; only
        after the commit is ACS asked to delete our old voucher through
        :meth:`_delete_unused_voucher`, so a refused delete never fails the
        replace and records the old number as ``REFUSED_DELETE`` for staff.
        """
        voucher_no = voucher_no.strip()
        current = AcsShipment.objects.select_related("order").get(
            pk=shipment.pk
        )
        cls._require_replaceable_voucher(current, voucher_no)
        expected_voucher_no = current.voucher_no

        client = acs_client.AcsClient()
        same_recipient_candidates = (
            AcsShipment.objects.real()
            .filter(
                voucher_request_unknown_q()
                | Q(
                    shipment_state__in=[
                        AcsShipmentState.NEW,
                        AcsShipmentState.PENDING_CREATION,
                    ],
                    pickup_list__isnull=True,
                )
            )
            .exclude(needs_no_voucher_q())
        )
        confirmed_by = cls._confirm_voucher_at_acs(
            client,
            current,
            voucher_no,
            confirmed_by_hand=confirmed_by_hand,
            same_recipient_candidates=same_recipient_candidates,
        )
        children = cls._fetch_multipart_vouchers(
            client, voucher_no, item_quantity=current.item_quantity
        )

        try:
            with transaction.atomic():
                fresh = lock_with_order(
                    AcsShipment.objects.filter(pk=shipment.pk)
                )
                if fresh.voucher_no != expected_voucher_no:
                    raise AcsVoucherResolutionError(
                        gettext(
                            "The shipment's voucher changed while you were "
                            "replacing it; reload the page and try again."
                        )
                    )
                cls._require_replaceable_voucher(fresh, voucher_no)
                our_number = fresh.voucher_no
                assert our_number is not None
                metadata = fresh.metadata or {}
                pickup_date = voucher_pickup_date(
                    metadata.get("create_request") or {}
                )
                metadata.pop("last_error", None)
                orphans = list(metadata.get("orphan_vouchers") or [])
                if our_number not in orphans:
                    orphans.append(our_number)
                metadata["orphan_vouchers"] = orphans
                replaced_vouchers = list(
                    metadata.get("replaced_vouchers") or []
                )
                replaced_vouchers.append(
                    {
                        "voucher_no": our_number,
                        # Deleting the main voucher at ACS deletes its children
                        # too (ACS manual, ACS_Delete_Voucher), but until it does
                        # they are ours and this order's.
                        "multipart_vouchers": list(
                            metadata.get("multipart_vouchers") or []
                        ),
                        "replaced_at": timezone.now().isoformat(),
                        "replaced_by_id": staff_id(user),
                        "confirmed_by": confirmed_by,
                    }
                )
                metadata["replaced_vouchers"] = replaced_vouchers
                metadata["multipart_vouchers"] = children
                fresh.voucher_no = voucher_no
                fresh.shipment_state = AcsShipmentState.NEW
                fresh.last_polled_at = None
                fresh.next_poll_at = None
                fresh.tracking_unknown_since = None
                fresh.stale_alert_sent = False
                fresh.metadata = metadata
                fresh._change_reason = (
                    f"Replaced voucher {our_number} with portal voucher "
                    f"{voucher_no}"
                )
                fresh.save(
                    update_fields=[
                        "voucher_no",
                        "shipment_state",
                        "last_polled_at",
                        "next_poll_at",
                        "tracking_unknown_since",
                        "stale_alert_sent",
                        "metadata",
                        "updated_at",
                    ]
                )
                AcsUnrecognisedVouchers._settle_unrecognised_vouchers(
                    [voucher_no, *children],
                    AcsUnrecognisedVoucherResolution.ADOPTED,
                    shipment=fresh,
                    user=user,
                )
                OrderHistory.log_note(
                    order=fresh.order,
                    note=(
                        f"ACS voucher {our_number} replaced by staff with "
                        f"portal voucher {voucher_no}."
                        + (
                            f" Confirmed by hand: {confirmed_by_hand.strip()}"
                            if confirmed_by == "staff"
                            else ""
                        )
                    ),
                )
                fresh.order.add_tracking_info(voucher_no, "acs")
        except IntegrityError as exc:
            raise cls._duplicate_voucher_error(voucher_no) from exc

        return AcsVoucherMinting._delete_unused_voucher(
            client, fresh, our_number, pickup_date
        )
