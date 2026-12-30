"""The ACS cash-on-delivery payouts and their reconciliation."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext
from djmoney.money import Money

from core.utils.ids import parse_id
from emails import send
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from shipping.interfaces import CollectedCash
from shipping.locks import lock_with_order
from shipping.parcel_reports import record_collected_cash
from shipping_acs import client as acs_client
from shipping_acs.emails import UnattributablePayouts
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsCodSettlementError,
    AcsPayoutReconciliationError,
)
from shipping_acs.models import AcsCodPayout, AcsShipment
from shipping_acs.services.common import parse_dt
from tenant.staff_actors import staff_id

logger = logging.getLogger(__name__)


#: ``Order.payment_method`` of an order ACS collected cash for, and the
#: provider of its payment-ledger row.
_COD_PAYMENT_METHOD = "acs_cod"


# The ACS_COD_Beneficiary_Info columns that tell one payout row from
# another. Hashed (with the payment date) into the idempotency key of a row
# that carries no voucher, so they are fields ACS fixes once the parcel is
# paid; the full row stays in ``raw_payload``.
_PAYOUT_IDENTITY_COLUMNS = (
    "Customer_Code",
    "POD",
    "Customer_RefNo_1",
    "Customer_RefNo_2",
    "Parcel_Sender",
    "Parcel_Receiver",
    "Parcel_Pickup_Date",
    "Parcel_Delivery_Date",
    "Parcel_COD_Amount",
    "COD_Amount_Cach",
    "COD_Amount_CreditCard",
    "COD_Payment_Date",
)


#: What a courier payout may differ from the shipment's COD amount by.
_PAYOUT_AMOUNT_TOLERANCE = Decimal("0.01")


def _payout_matches_cod_amount(row: dict, shipment: AcsShipment) -> bool:
    """Whether the payout row pays out the COD amount the shipment collects.
    An unreadable amount does not match."""
    try:
        paid_out = Decimal(str(row.get("Parcel_COD_Amount")))
    except InvalidOperation:
        return False
    return (
        abs(paid_out - shipment.cod_amount.amount) <= _PAYOUT_AMOUNT_TOLERANCE
    )


def _payout_row_fingerprint(
    row: dict[str, Any], payment_date: date | None
) -> str:
    """Stable SHA-256 of the fields that identify a payout row.

    The upsert key of ``AcsCodPayout`` rows with no voucher: the same ACS
    row fetched again hashes the same, two different rows of one payment
    date hash differently.
    """
    canonical = json.dumps(
        [
            str(row.get(column) or "").strip()
            for column in _PAYOUT_IDENTITY_COLUMNS
        ]
        + [payment_date.isoformat() if payment_date else ""],
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class AcsCod:
    """The cash ACS collects on delivery and pays out to the store."""

    @classmethod
    def reconcile_cod_payouts(
        cls,
        *,
        cod_payment_date: date | None = None,
        user_locals: str = "GR",
        silent_for_customer: bool = False,
    ) -> dict[str, int]:
        """Mirror ACS_COD_Beneficiary_Info into AcsCodPayout rows.

        Idempotent: re-runs upsert by ``(voucher_no, cod_payment_date)``
        (by ``row_fingerprint`` for a row with no readable voucher).
        Each row is linked back to its ``AcsShipment`` when the
        matching voucher number is found locally — accounting can then
        join through to the originating ``Order`` for reconciliation.

        Per the ACS PDF ("ACS_COD_Beneficiary_Info" demo response) the
        payout row carries the voucher number in ``POD`` — there is NO
        ``Voucher_No`` column (the original implementation assumed one
        and silently skipped every real payout row for 10 weeks; prod,
        discovered 2026-07-11). ``Customer_RefNo_1`` /
        ``Customer_RefNo_2`` echo the ``Reference_Key1/2`` we send at
        voucher mint (``order.id`` / ``order.uuid``) and serve as
        fallback match keys when ``POD`` is EMPTY — never when it is
        readable but unknown, which is a parcel that is not ours. A payout
        that remits a different sum than the shipment's COD amount is left
        unattributed for staff, never settled at the shipment's amount.

        ``silent_for_customer=True`` suppresses the customer-facing
        COMPLETED email/toast for orders flipped by this run. Both
        callers pass it: the backfill command (weeks-old orders must
        not suddenly email customers) and the nightly beat task (the
        customer already got the DELIVERED notification and paid the
        courier in person — site-owner decision 2026-07-11 that the
        COD reconcile never emails customers). Internal state still
        flows: order_paid fires, history is logged, status advances.

        Returns a counters dict for the Celery task to log. ``upserted``
        counts rows with a voucher. ``skipped`` counts rows with no
        readable voucher and no reference match: they are stored too (no
        voucher, keyed on ``AcsCodPayout.row_fingerprint``) but not
        attributed, and together with ``unmatched`` rows they alert the
        store's operators because unmatched payout money must be
        investigated.
        """
        client = acs_client.AcsClient()
        rows = client.cod_beneficiary_info(
            cod_payment_date=(
                cod_payment_date.isoformat() if cod_payment_date else ""
            ),
            user_locals=user_locals,
        )

        upserted = 0
        linked = 0
        skipped = 0
        # Distinct from ``skipped``: the voucher was readable, we just do
        # not know it. Money we cannot attribute, not money we cannot see.
        unmatched = 0
        for row in rows:
            # ``POD`` carries the voucher number on the wire (ACS PDF,
            # ACS_COD_Beneficiary_Info Table_Data schema).
            voucher_no = str(row.get("POD") or "").strip()

            shipment = None
            if voucher_no:
                shipment = AcsShipment.objects.filter(
                    voucher_no=voucher_no
                ).first()
            else:
                # The reference keys are only a fallback for a row whose
                # voucher could not be read. A voucher that IS readable
                # but unknown is somebody else's parcel (one made by hand
                # in the ACS portal, say): letting its free-text
                # reference pick one of our orders would mark that order
                # paid for a payout that is not its own.
                ref1 = str(row.get("Customer_RefNo_1") or "").strip()
                if (order_id := parse_id(ref1)) is not None:
                    shipment = AcsShipment.objects.filter(
                        order_id=order_id
                    ).first()
                if shipment is None:
                    ref2 = str(row.get("Customer_RefNo_2") or "").strip()
                    if ref2:
                        try:
                            shipment = AcsShipment.objects.filter(
                                order__uuid=ref2
                            ).first()
                        except ValidationError, ValueError:
                            shipment = None
            if shipment is not None and not _payout_matches_cod_amount(
                row, shipment
            ):
                # Remitted a different sum than the shipment collects:
                # settling at the shipment's amount would book money that
                # never arrived (or hide money that did). Left unattributed
                # so it lands in staff review with the other payouts no
                # shipment explains.
                logger.error(
                    "reconcile_cod_payouts: payout for voucher %r pays out "
                    "%r but shipment %s collects %s — not settling the "
                    "order, staff review",
                    voucher_no or shipment.voucher_no,
                    row.get("Parcel_COD_Amount"),
                    shipment.pk,
                    shipment.cod_amount,
                )
                shipment = None
            # When a shipment matched, its voucher number is canonical
            # for the payout row — covers both an empty POD (Greek PDF
            # demo shows one) and a POD value we failed to recognise.
            if shipment is not None and shipment.voucher_no:
                voucher_no = shipment.voucher_no

            payment_date = parse_datetime(row.get("COD_Payment_Date") or "")
            payment_date_only = (
                payment_date.date() if payment_date else cod_payment_date
            )

            defaults = {
                "shipment": shipment,
                "customer_code": str(row.get("Customer_Code", "") or "")[:32],
                "pod": str(row.get("POD", "") or "")[:255],
                "parcel_sender": str(row.get("Parcel_Sender", "") or "")[:255],
                "parcel_receiver": str(row.get("Parcel_Receiver", "") or "")[
                    :255
                ],
                "parcel_pickup_date": parse_dt(row.get("Parcel_Pickup_Date")),
                "parcel_delivery_date": parse_dt(
                    row.get("Parcel_Delivery_Date")
                ),
                "customer_ref_no_1": str(row.get("Customer_RefNo_1", "") or "")[
                    :32
                ],
                "customer_ref_no_2": str(row.get("Customer_RefNo_2", "") or "")[
                    :64
                ],
                "cod_amount_total": Money(
                    Decimal(str(row.get("Parcel_COD_Amount", 0) or 0)),
                    "EUR",
                ),
                "cod_amount_cash": Money(
                    Decimal(str(row.get("COD_Amount_Cach", 0) or 0)),
                    "EUR",
                ),
                "cod_amount_card": Money(
                    Decimal(str(row.get("COD_Amount_CreditCard", 0) or 0)),
                    "EUR",
                ),
                "raw_payload": row,
            }

            if not voucher_no:
                # No voucher could be read (empty POD, neither
                # Customer_RefNo matched). The row is still real money,
                # so it is stored like any other, keyed on a fingerprint
                # of what identifies it: with no voucher there is no
                # other key, and an empty voucher_no would make every
                # such row of a date the same row.
                skipped += 1
                logger.warning(
                    "reconcile_cod_payouts: payout row has no readable "
                    "voucher — POD=%r Customer_RefNo_1=%r "
                    "Customer_RefNo_2=%r Parcel_COD_Amount=%r "
                    "Parcel_Delivery_Date=%r",
                    row.get("POD"),
                    row.get("Customer_RefNo_1"),
                    row.get("Customer_RefNo_2"),
                    row.get("Parcel_COD_Amount"),
                    row.get("Parcel_Delivery_Date"),
                )
                AcsCodPayout.objects.update_or_create(
                    row_fingerprint=_payout_row_fingerprint(
                        row, payment_date_only
                    ),
                    defaults={
                        **defaults,
                        "voucher_no": "",
                        "cod_payment_date": payment_date_only,
                    },
                )
                continue

            AcsCodPayout.objects.update_or_create(
                voucher_no=voucher_no,
                cod_payment_date=payment_date_only,
                defaults=defaults,
            )
            upserted += 1

            # COD payment confirmation. ACS only returns a payout row
            # once the courier has remitted the cash to us, so reaching
            # this branch means the customer DID pay on delivery.
            # Idempotent: a payout reconciled before is booked already.
            if shipment is not None:
                settled = cls._record_collection(
                    shipment,
                    voucher_no=voucher_no,
                    silent_for_customer=silent_for_customer,
                )
                if settled is CashSettlement.ANOTHER_ORDERS:
                    # Released by :meth:`release_payout`.
                    unmatched += 1
                else:
                    linked += 1
            else:
                # ACS remitted money for a voucher that is not ours to
                # recognise. The row IS persisted (it is real money, and
                # the raw payload is the only record of it), but nothing
                # here can attribute it, so it needs a human.
                #
                # This used to be invisible: ``skipped`` counts only rows
                # whose voucher could not be READ at all, so a row with a
                # perfectly legible but unknown voucher was upserted,
                # counted as a success, and never alerted. Production
                # 2026-09-08 held two of them — 2417791935 (2026-06-11,
                # EUR 24.49) and 2431665832 (2026-08-20, EUR 24.97), both
                # on our own Customer_Code, both hand-made in the ACS
                # portal rather than minted by the shop — and 30 days of
                # logs contained not one unmatched-payout warning.
                unmatched += 1
                # The amounts as booked on the payout row (the raw ACS
                # strings stay in its raw_payload).
                logger.warning(
                    "reconcile_cod_payouts: payout matches no shipment — "
                    "voucher=%r customer_code=%r amount=%s cash=%s card=%s "
                    "delivered=%r picked_up=%r receiver=%r sender=%r "
                    "ref1=%r ref2=%r cod_payment_date=%r",
                    voucher_no,
                    row.get("Customer_Code"),
                    defaults["cod_amount_total"].amount,
                    defaults["cod_amount_cash"].amount,
                    defaults["cod_amount_card"].amount,
                    row.get("Parcel_Delivery_Date"),
                    row.get("Parcel_Pickup_Date"),
                    row.get("Parcel_Receiver"),
                    row.get("Parcel_Sender"),
                    row.get("Customer_RefNo_1"),
                    row.get("Customer_RefNo_2"),
                    payment_date_only,
                )

        if skipped or unmatched:
            cls._alert_admins_unmatched_payouts(
                skipped=skipped,
                unmatched=unmatched,
                cod_payment_date=cod_payment_date,
            )

        logger.info(
            "reconcile_cod_payouts: cod_payment_date=%s rows=%s upserted=%s "
            "linked=%s unmatched=%s unreadable=%s",
            cod_payment_date,
            len(rows),
            upserted,
            linked,
            unmatched,
            skipped,
        )

        return {
            "upserted": upserted,
            "linked": linked,
            "skipped": skipped,
            "unmatched": unmatched,
            "rows": len(rows),
        }

    @staticmethod
    def _alert_admins_unmatched_payouts(
        *,
        skipped: int,
        unmatched: int = 0,
        cod_payment_date: date | None,
    ) -> None:
        """Email the tenant's operators about unattributable payout rows.

        Either kind means ACS remitted COD money we can't tie to an
        order — silently dropping them is how the original Voucher_No
        mapping bug went unnoticed for 10 weeks. The two are reported
        separately because they need different follow-up:

        * ``unmatched`` — the voucher was legible, we just don't know
          it. In practice a voucher created by hand in the ACS portal
          rather than minted by the shop, so the money is real and the
          parcel simply never existed here. Reconcile it as an
          off-system sale.
        * ``skipped`` — no voucher could be read at all (empty ``POD``
          and neither ``Customer_RefNo`` matched). Nothing identifies
          the row; it needs the ACS beneficiary report to interpret.

        Both kinds are stored, so the email only points at the payout
        list's "matches no shipment" filter, which is what the
        dashboard's counter counts too.

        Best-effort: an SMTP failure must not fail the reconcile itself
        (the payout rows are already persisted).
        """
        try:
            send.send_email(
                "ops.unattributable_cod_payouts",
                UnattributablePayouts(
                    unmatched=unmatched,
                    skipped=skipped,
                    cod_payment_date=cod_payment_date,
                ),
            )
        except Exception as exc:
            logger.error(
                "reconcile_cod_payouts: failed to send unmatched-payout "
                "admin alert: %s",
                exc,
            )

    @classmethod
    def record_cod_received_outside_acs(
        cls, shipment: AcsShipment, *, user, note: str
    ) -> AcsShipment:
        """Record that the merchant was paid this parcel's COD by another route.

        ACS's payout statement is the default evidence a COD parcel was
        remitted, and ``AcsCodPayout`` is never forged to say otherwise.
        When the money demonstrably arrived without ACS ever reporting it
        (production order 73: delivered 2026-05-23, no payout on any date
        ACS reports, merchant confirms receipt), this is the explicit,
        audited way to settle the parcel. It stamps who/when/why on the
        shipment, which the unremitted-COD watcher then skips, and marks
        the order paid through the same path the reconcile uses (a no-op
        when an operator already did).

        Refuses unless the parcel is a delivered COD shipment with an
        amount due, has no ACS payout row, and is not already recorded.
        Atomic under the shipment row lock, so a double submit settles
        once and the second call is refused.
        """
        note = (note or "").strip()
        if not note:
            raise AcsCodSettlementError(gettext("A note is required."))

        with transaction.atomic():
            locked = lock_with_order(AcsShipment.objects.filter(pk=shipment.pk))
            if not cls.collects_cash(locked):
                raise AcsCodSettlementError(
                    gettext(
                        "Only a cash-on-delivery shipment with an amount due "
                        "can be settled."
                    )
                )
            if locked.shipment_state != AcsShipmentState.DELIVERED:
                raise AcsCodSettlementError(
                    gettext(
                        "Only a delivered shipment can be settled "
                        "(this one is %(state)s)."
                    )
                    % {"state": locked.get_shipment_state_display()}
                )
            # ACS reports a delivery against the voucher, so a delivered
            # shipment has one; the settlement is booked against it.
            voucher_no = locked.voucher_no
            if not voucher_no:
                raise AcsCodSettlementError(
                    gettext(
                        "This shipment has no ACS voucher to settle against."
                    )
                )
            if locked.cod_received_outside_acs_at is not None:
                raise AcsCodSettlementError(
                    gettext(
                        "This shipment is already recorded as received "
                        "outside ACS."
                    )
                )
            if AcsCodPayout.objects.filter(voucher_no=voucher_no).exists():
                raise AcsCodSettlementError(
                    gettext(
                        "ACS already reported a payout for this voucher; "
                        "there is nothing to settle."
                    )
                )

            locked.cod_received_outside_acs_at = timezone.now()
            locked.cod_received_outside_acs_by_id = staff_id(user)
            locked.cod_received_outside_acs_note = note
            locked._change_reason = "COD received outside ACS"
            locked.save(
                update_fields=[
                    "cod_received_outside_acs_at",
                    "cod_received_outside_acs_by_id",
                    "cod_received_outside_acs_note",
                ]
            )
            settled = cls._record_collection(
                locked, voucher_no=voucher_no, silent_for_customer=True
            )
            if settled is CashSettlement.ANOTHER_ORDERS:
                raise AcsCodSettlementError(
                    gettext(
                        "The cash of this voucher is already recorded on "
                        "another order."
                    )
                )

        logger.info(
            "ACS COD received outside ACS: order=%s voucher=%s amount=%s "
            "recorded_by=%s",
            locked.order_id,
            locked.voucher_no,
            locked.cod_amount,
            user.pk,
        )
        return locked

    @staticmethod
    def reconcile_cod_payout(payout: AcsCodPayout, *, user, note: str):
        """Record that staff accounted for a payout no shipment explains.

        Money ACS paid for a voucher the store never minted (or with no
        readable voucher at all) can never be linked to an order, so
        nothing but a person can close it. This stamps who, when and why;
        the dashboard counter (``attention.unattributed_payouts``) then
        stops counting the row. The row itself is never edited or deleted.

        Refuses a blank note, a payout already tied to a shipment (it is
        attributed, nothing to reconcile) and one already reconciled.
        Atomic under the row lock, so a double submit reconciles once.
        """
        note = (note or "").strip()
        if not note:
            raise AcsPayoutReconciliationError(gettext("A note is required."))

        with transaction.atomic():
            locked = AcsCodPayout.objects.select_for_update().get(pk=payout.pk)
            if locked.shipment_id is not None:
                raise AcsPayoutReconciliationError(
                    gettext(
                        "This payout is tied to a shipment; there is "
                        "nothing to reconcile."
                    )
                )
            if locked.reconciled_at is not None:
                raise AcsPayoutReconciliationError(
                    gettext("This payout is already reconciled.")
                )
            locked.reconciled_at = timezone.now()
            locked.reconciled_by_id = staff_id(user)
            locked.reconciliation_note = note
            locked.save(
                update_fields=[
                    "reconciled_at",
                    "reconciled_by_id",
                    "reconciliation_note",
                    "updated_at",
                ]
            )

        logger.info(
            "ACS COD payout reconciled: payout=%s voucher=%r amount=%s "
            "reconciled_by=%s",
            locked.pk,
            locked.voucher_no,
            locked.cod_amount_total,
            user.pk,
        )
        return locked

    @classmethod
    def _record_collection(
        cls,
        shipment: AcsShipment,
        *,
        voucher_no: str,
        silent_for_customer: bool = False,
    ) -> CashSettlement:
        """Book the cash ACS collected with *shipment* on its order
        (``shipping.parcel_reports.record_collected_cash``).

        *voucher_no* is the shipment's voucher, which the caller's evidence
        names (the payout row, or the delivered shipment's own); the
        collection is recorded under it.
        """
        return record_collected_cash(
            shipment,
            cls.collected_cash(shipment, voucher_no=voucher_no),
            silent_for_customer=silent_for_customer,
        )

    @staticmethod
    def release_payout(voucher_no: str) -> None:
        """Money no order was given: the payouts of *voucher_no* wait for staff
        with the others no shipment explains (``unattributed_payout_q``)."""
        AcsCodPayout.objects.filter(voucher_no=voucher_no).update(
            shipment=None, updated_at=timezone.now()
        )

    @staticmethod
    def collects_cash(shipment: AcsShipment) -> bool:
        """Whether ACS collects an amount for *shipment* on delivery."""
        return (
            shipment.charge_type == AcsChargeType.COD
            and shipment.cod_amount.amount > 0
        )

    @staticmethod
    def collected_cash(
        shipment: AcsShipment, *, voucher_no: str
    ) -> CollectedCash:
        """The cash ACS collects with *shipment*, under its *voucher_no*."""
        return CollectedCash(
            amount=shipment.cod_amount,
            provider=_COD_PAYMENT_METHOD,
            reference=voucher_no,
        )

    @staticmethod
    def unbooked_collections() -> QuerySet[AcsShipment]:
        """The shipments whose cash ACS paid out, or staff recorded as
        received outside ACS, and that :meth:`_record_collection` would still
        book."""
        paid_out = AcsCodPayout.objects.filter(
            shipment=OuterRef("pk"), voucher_no=OuterRef("voucher_no")
        )
        return AcsShipment.objects.real().filter(
            Q(Exists(paid_out)) | Q(cod_received_outside_acs_at__isnull=False),
            OfflineSettlementService.is_unbooked_q(
                _COD_PAYMENT_METHOD, "voucher_no"
            ),
            voucher_no__isnull=False,
            cod_amount__gt=0,
        )
