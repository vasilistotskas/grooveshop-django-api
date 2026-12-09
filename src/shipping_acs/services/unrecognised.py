"""The vouchers ACS holds that match no shipment of ours."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import date
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext

from emails import send
from shipping_acs import client as acs_client
from shipping_acs.attention import voucher_requests_waiting
from shipping_acs.emails import UnrecognisedVouchers
from shipping_acs.exceptions import AcsVoucherResolutionError
from shipping_acs.models import AcsShipment, AcsUnrecognisedVoucher
from shipping_acs.models.unrecognised_voucher import (
    AcsUnrecognisedVoucherResolution,
    AcsUnrecognisedVoucherSource,
)
from shipping_acs.services.mint_claims import AcsMintClaims
from tenant.staff_actors import staff_id

logger = logging.getLogger(__name__)


class AcsUnrecognisedVouchers:
    """Vouchers ACS holds that match no shipment of ours: found, kept,
    raised to staff, settled, deleted or marked checked."""

    @staticmethod
    def _settle_unrecognised_vouchers(
        numbers: Iterable[str],
        resolution: AcsUnrecognisedVoucherResolution,
        *,
        shipment: AcsShipment | None = None,
        user: Any = None,
        note: str = "",
    ) -> None:
        """Resolve the open rows ACS named for numbers our own code has
        now accounted for: a shipment saved them, staff adopted them, or
        a mint deleted its duplicate at ACS."""
        AcsUnrecognisedVoucher.objects.filter(
            voucher_no__in=list(numbers), resolved_at__isnull=True
        ).update(
            resolved_at=timezone.now(),
            resolution=resolution,
            resolved_by_id=staff_id(user),
            resolution_note=note,
            shipment=shipment,
        )

    @classmethod
    def vouchers_matching_no_shipment(cls, numbers: Iterable[str]) -> list[str]:
        """The numbers that are neither a shipment's voucher nor a child
        voucher of one (``metadata["multipart_vouchers"]``), sorted.

        None while a mint of the store is in flight
        (:meth:`_mint_in_flight`): ACS may be naming the voucher it just
        made for us, so the run defers and the next one decides.
        """
        wanted = {str(number).strip() for number in numbers} - {""}
        if not wanted:
            return []
        if AcsMintClaims._mint_in_flight():
            logger.info(
                "ACS named voucher(s) %s while a voucher request is in "
                "flight; not judged until it is saved.",
                sorted(wanted),
            )
            return []
        known = set(
            AcsShipment.objects.filter(voucher_no__in=wanted).values_list(
                "voucher_no", flat=True
            )
        )
        return sorted(
            number
            for number in wanted - known
            if not AcsShipment.objects.filter(
                metadata__multipart_vouchers__contains=[number]
            ).exists()
        )

    @classmethod
    def _raise_unrecognised_vouchers(
        cls, named: Iterable[str], pickup_date: date
    ) -> None:
        """Keep the vouchers ACS named that match no shipment, and tell
        staff about each the first time. Never raises: the pickup-list
        run it follows has already happened at ACS."""
        try:
            AcsMintClaims._record_expired_claims()
            unrecognised = cls.vouchers_matching_no_shipment(named)
            if not unrecognised:
                return
            first_time = cls._keep_unrecognised_vouchers(
                unrecognised,
                pickup_date,
                source=AcsUnrecognisedVoucherSource.PICKUP_LIST,
            )
            logger.warning(
                "ACS named voucher(s) matching no shipment on the pickup "
                "list of %s: %s (first time: %s)",
                pickup_date,
                unrecognised,
                first_time,
            )
            if first_time:
                send.send_email(
                    "ops.acs_unrecognised_vouchers",
                    UnrecognisedVouchers(
                        vouchers=first_time, pickup_date=pickup_date
                    ),
                )
        except Exception:
            logger.exception(
                "Could not record the vouchers ACS named for %s", pickup_date
            )

    @staticmethod
    def _keep_unrecognised_vouchers(
        numbers: list[str],
        pickup_date: date,
        *,
        source: AcsUnrecognisedVoucherSource,
        duplicate_of: AcsShipment | None = None,
    ) -> list[str]:
        """Record vouchers ACS holds that no shipment uses, one row per
        number whoever finds it first (a refused pickup list, or our own
        delete ACS refused), and return the numbers recorded now for the
        first time. Counted by ``attention.unrecognised_vouchers``.

        The more specific fact wins, never the other way round: when our
        own refused delete meets a row a pickup list made, the row learns
        that it is our unused voucher and which shipment it came from. A
        row staff had marked CHECKED is reopened then: they judged it
        without knowing it is ours and that ACS will not delete it, so it
        may be a live, billed voucher nobody is acting on. A row resolved
        as ADOPTED is reopened too: a later replace retired it and ACS
        refused to delete it, so no shipment uses it now. A row resolved
        as DELETED (dead at ACS, which is why our delete is refused now)
        keeps its resolution and gains the link only.
        """
        now = timezone.now()
        first_time: list[str] = []
        with transaction.atomic():
            for voucher_no in numbers:
                row, created = AcsUnrecognisedVoucher.objects.get_or_create(
                    voucher_no=voucher_no,
                    defaults={
                        "pickup_date": pickup_date,
                        "first_seen_at": now,
                        "last_seen_at": now,
                        "source": source,
                        "duplicate_of": duplicate_of,
                    },
                )
                if created:
                    first_time.append(voucher_no)
                elif source == AcsUnrecognisedVoucherSource.REFUSED_DELETE:
                    row.source = source
                    row.duplicate_of = duplicate_of
                    if row.resolution in (
                        AcsUnrecognisedVoucherResolution.CHECKED,
                        AcsUnrecognisedVoucherResolution.ADOPTED,
                    ):
                        row.resolved_at = None
                        row.resolution = ""
                        row.resolved_by_id = None
                        row.shipment = None
                    row.save(
                        update_fields=[
                            "source",
                            "duplicate_of",
                            "resolved_at",
                            "resolution",
                            "resolved_by_id",
                            "shipment",
                            "updated_at",
                        ]
                    )
            AcsUnrecognisedVoucher.objects.filter(
                voucher_no__in=numbers
            ).update(last_seen_at=now)
        return first_time

    @staticmethod
    def _open_unrecognised_voucher(
        row: AcsUnrecognisedVoucher,
    ) -> AcsUnrecognisedVoucher:
        fresh = AcsUnrecognisedVoucher.objects.get(pk=row.pk)
        if fresh.resolved_at is not None:
            raise AcsVoucherResolutionError(
                gettext("Voucher %(voucher)s is already resolved.")
                % {"voucher": fresh.voucher_no}
            )
        return fresh

    @classmethod
    def delete_unrecognised_voucher(
        cls, row: AcsUnrecognisedVoucher, *, user: Any, note: str
    ) -> None:
        """Delete at ACS a voucher that matches no shipment.

        ``ACS_Delete_Voucher`` works only while the voucher is on no
        pickup list (manual, April 2026, p. 11-12); ACS's refusal is
        raised as is and the row stays open. ``note`` (why staff delete
        it) is kept on the row.

        Why no store-wide lock around the ACS call (the call stays outside
        any transaction, as every ACS call here): ACS gives every create a
        new number, so the voucher being deleted can only be the answer of
        a request already sent when the checks below run. Every such
        request is visible then: a mint claim younger than its TTL (in
        flight: refused), a claim past its TTL (turned into a waiting
        order first by :meth:`_record_expired_claims`: refused), or a
        recorded unknown outcome (a waiting order: refused). A request
        sent after the checks cannot return this number, so a lock would
        only delay the store's mints without closing any case.
        """

        AcsMintClaims._record_expired_claims()
        with transaction.atomic():
            # The row lock serialises two deletes of the same row.
            fresh = AcsUnrecognisedVoucher.objects.select_for_update().get(
                pk=row.pk
            )
            if fresh.resolved_at is not None:
                raise AcsVoucherResolutionError(
                    gettext("Voucher %(voucher)s is already resolved.")
                    % {"voucher": fresh.voucher_no}
                )
            # A shipment's own live voucher (or a child of it) is never
            # deleted from here. Its recorded duplicates and earlier
            # vouchers (``orphan_vouchers``, ``previous_vouchers``) may
            # be: they are exactly what should go.
            if AcsShipment.objects.filter(
                Q(voucher_no=fresh.voucher_no)
                | Q(metadata__multipart_vouchers__contains=[fresh.voucher_no])
            ).exists():
                raise AcsVoucherResolutionError(
                    gettext(
                        "Voucher %(voucher)s now belongs to a shipment: "
                        "cancel it from that shipment instead."
                    )
                    % {"voucher": fresh.voucher_no}
                )
            if AcsMintClaims._mint_in_flight():
                raise AcsVoucherResolutionError(
                    gettext(
                        "A voucher request is in progress and voucher "
                        "%(voucher)s may be its answer. Try again in a few "
                        "minutes."
                    )
                    % {"voucher": fresh.voucher_no}
                )
            # The voucher may be the only copy of a waiting order's lost
            # voucher, and a delete cannot be undone (an order whose
            # voucher is gone at ACS cannot adopt it). Staff resolve the
            # waiting orders first. An order that no longer needs a
            # voucher (retired shipment, canceled order) does not hold
            # this back: its lost voucher, if any, is one to delete.
            waiting = sorted(
                voucher_requests_waiting().values_list("order_id", flat=True)
            )
            if waiting:
                raise AcsVoucherResolutionError(
                    gettext(
                        "Voucher %(voucher)s may be the lost voucher of order "
                        "%(orders)s, whose voucher request has an unknown "
                        "outcome. Resolve that first: adopt the voucher from "
                        "the order's ACS shipment if it is the order's, or "
                        "request again if not."
                    )
                    % {
                        "voucher": fresh.voucher_no,
                        "orders": ", ".join(f"#{n}" for n in waiting),
                    }
                )
        acs_client.AcsClient().delete_voucher(fresh.voucher_no)
        AcsUnrecognisedVoucher.objects.filter(
            pk=fresh.pk, resolved_at__isnull=True
        ).update(
            resolved_at=timezone.now(),
            resolution=AcsUnrecognisedVoucherResolution.DELETED,
            resolved_by_id=staff_id(user),
            resolution_note=note,
        )

    @classmethod
    def mark_unrecognised_voucher_checked(
        cls, row: AcsUnrecognisedVoucher, *, user: Any, note: str
    ) -> None:
        """Staff know the voucher (made in ACS's portal, already handled):
        stop counting it, keeping why."""
        fresh = cls._open_unrecognised_voucher(row)
        AcsUnrecognisedVoucher.objects.filter(
            pk=fresh.pk, resolved_at__isnull=True
        ).update(
            resolved_at=timezone.now(),
            resolution=AcsUnrecognisedVoucherResolution.CHECKED,
            resolved_by_id=staff_id(user),
            resolution_note=note,
        )
