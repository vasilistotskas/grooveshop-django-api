"""The daily ACS pickup list (manifest)."""

from __future__ import annotations

import logging
from datetime import date, timedelta

from django.conf import settings
from django.core import cache as django_cache
from django.db import transaction
from django.utils import timezone

from shipping_acs import client as acs_client
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsError,
    AcsUnprintedVouchersError,
)
from shipping_acs.models import AcsPickupList, AcsPickupListRun, AcsShipment
from shipping_acs.models.pickup_list_run import AcsPickupListRunOutcome
from shipping_acs.services.unrecognised import AcsUnrecognisedVouchers
from tenant import credentials as tenant_credentials

logger = logging.getLogger(__name__)


class _PickupRunTrace:
    """What one pickup-list attempt saw, written out as an
    :class:`AcsPickupListRun` whatever the attempt came to."""

    def __init__(self, pickup_date: date, *, issued_by_id: int | None):
        self.pickup_date = pickup_date
        self.issued_by_id = issued_by_id
        self.started_at = timezone.now()
        self.candidate_vouchers: list[str] = []
        self.unprinted_acs: list[str] = []
        self.unprinted_local: list[str] = []
        self.acs_message = ""
        self.adopted = False
        self.silent = False

    def finish(
        self,
        outcome: str,
        *,
        error_message: str = "",
        pickup_list: AcsPickupList | None = None,
    ) -> None:
        """Persist the run. A failed write is logged, never raised: the
        attempt it describes has already happened at ACS."""
        try:
            with transaction.atomic():
                AcsPickupListRun.objects.create(
                    pickup_date=self.pickup_date,
                    started_at=self.started_at,
                    outcome=outcome,
                    candidate_vouchers=self.candidate_vouchers,
                    unprinted_vouchers_acs=self.unprinted_acs,
                    unprinted_vouchers_local=self.unprinted_local,
                    acs_message=self.acs_message,
                    error_message=error_message,
                    pickup_list=pickup_list,
                    issued_by_id=self.issued_by_id,
                )
        except Exception:
            logger.warning(
                "Could not record the ACS pickup list run for %s",
                self.pickup_date,
                exc_info=True,
            )


class AcsPickupLists:
    """The daily pickup list (manifest) of the store's vouchers."""

    @classmethod
    def issue_daily_pickup_list(
        cls,
        *,
        pickup_date: date | None = None,
        billing_code: str | None = None,
        issued_by_id: int | None = None,
    ) -> AcsPickupList | None:
        """Single-flight wrapper around :meth:`_issue_pickup_list_unlocked`.

        This is invoked from BOTH the Mon–Fri beat task
        (``issue_daily_acs_pickup_list``) AND the admin "issue now" view
        (``AcsPickupListIssueView``), so two invocations can race — each
        reads the same candidates (Phase 1) and both call
        ``ACS_Issue_Pickup_List`` (Phase 2), double-issuing the manifest
        at ACS; the loser's Phase-3 ``AcsPickupList`` INSERT then either
        lands a spurious empty list or trips the unique ``pickup_list_no``
        constraint with an uncaught ``IntegrityError``. A Redis
        ``cache.add`` mutex (atomic SET NX) makes the issue single-flight
        cluster-wide — mirrors ``poll_acs_tracking_batch``. The loser
        skips and returns ``None``. DummyCache in tests always "acquires",
        so tests are unaffected; the short TTL auto-releases if a worker
        dies mid-issue.
        """
        lock_key = "acs:pickup_list:lock"
        lock_ttl = 5 * 60
        if not django_cache.cache.add(lock_key, 1, lock_ttl):
            logger.info(
                "issue_daily_pickup_list: another run holds the lock — "
                "skipping to avoid a double-issue."
            )
            return None
        try:
            return cls._issue_pickup_list_unlocked(
                pickup_date=pickup_date,
                billing_code=billing_code,
                issued_by_id=issued_by_id,
            )
        finally:
            django_cache.cache.delete(lock_key)

    @classmethod
    def _issue_pickup_list_unlocked(
        cls,
        *,
        pickup_date: date | None = None,
        billing_code: str | None = None,
        issued_by_id: int | None = None,
    ) -> AcsPickupList | None:
        """Run :meth:`_attempt_pickup_list` and record the attempt.

        Every outcome leaves an :class:`AcsPickupListRun`, so "why was no
        pickup list issued on date X" is answered by the database: the
        beat task and the admin "issue now" action both land here.
        """
        the_date = pickup_date or timezone.localdate()
        trace = _PickupRunTrace(the_date, issued_by_id=issued_by_id)
        try:
            result = cls._attempt_pickup_list(
                pickup_date=the_date,
                billing_code=billing_code,
                issued_by_id=issued_by_id,
                trace=trace,
            )
        except AcsUnprintedVouchersError as exc:
            trace.finish(
                AcsPickupListRunOutcome.BLOCKED_UNPRINTED_SILENT
                if trace.silent
                else AcsPickupListRunOutcome.BLOCKED_UNPRINTED,
                error_message=exc.error_message,
            )
            raise
        except Exception as exc:
            trace.finish(AcsPickupListRunOutcome.ERROR, error_message=str(exc))
            raise
        finally:
            # The voucher numbers ACS itself named as unprinted. One that
            # is no shipment's voucher was dropped here before #622.
            AcsUnrecognisedVouchers._raise_unrecognised_vouchers(
                trace.unprinted_acs, the_date
            )
        if result is None:
            trace.finish(AcsPickupListRunOutcome.NOTHING_TO_ISSUE)
        else:
            trace.finish(
                AcsPickupListRunOutcome.ADOPTED
                if trace.adopted
                else AcsPickupListRunOutcome.ISSUED,
                pickup_list=result,
            )
        return result

    @classmethod
    def _attempt_pickup_list(
        cls,
        *,
        pickup_date: date,
        billing_code: str | None,
        issued_by_id: int | None,
        trace: _PickupRunTrace,
    ) -> AcsPickupList | None:
        """Finalise the day's vouchers via ``ACS_Issue_Pickup_List``.

        Three-phase design — same shape as ``create_voucher_for_order``
        — so the ACS API call is never made while a Postgres row lock
        is held. With ``idle_in_transaction_session_timeout=10000`` a
        slow ACS response would otherwise abort the transaction
        AFTER ACS has already issued the manifest, leaving the courier
        with a list and us with nothing.

        Phase 1 — read candidates (no lock; the linkage we write back
                  uses the candidate IDs, not these row references).
        Phase 2 — call ACS_Issue_Pickup_List with no transaction open.
        Phase 3 — short atomic block: re-confirm candidates with
                  ``select_for_update``, create the pickup list row,
                  bulk-update shipments. The lock duration here is
                  bounded by an INSERT and an UPDATE — sub-second.

        Returns the created :class:`AcsPickupList` or ``None`` when no
        candidate shipments are eligible (idempotent on re-run).
        """
        the_date = pickup_date

        # --- Phase 1: collect candidates, no lock ---
        candidate_rows = list(
            AcsShipment.objects.real()
            .filter(
                voucher_no__isnull=False,
                pickup_list__isnull=True,
                shipment_state=AcsShipmentState.NEW,
            )
            .values_list(
                "id",
                "voucher_no",
                "label_printed_at",
                "order_id",
                "created_at",
                "last_event_at",
                "metadata",
            )
        )
        candidates = [row[0] for row in candidate_rows]
        trace.candidate_vouchers = [row[1] for row in candidate_rows]
        if not candidates:
            logger.info(
                "issue_daily_pickup_list: no candidate shipments for %s",
                the_date,
            )
            return None

        # Advisory pre-flight: ACS is the authority on what "printed"
        # means (a label printed from their portal never reaches us), so
        # this never blocks the call — it just puts the likely reason for
        # a rejection in the log BEFORE ACS returns it.
        unprinted_locally = [row[1] for row in candidate_rows if row[2] is None]
        trace.unprinted_local = unprinted_locally
        if unprinted_locally:
            logger.warning(
                "issue_daily_pickup_list: %s of %s candidate voucher(s) have "
                "no local label_printed_at for %s — ACS rejects a pickup "
                "list containing unprinted vouchers: %s",
                len(unprinted_locally),
                len(candidates),
                the_date,
                unprinted_locally,
            )

        # --- Phase 2: ACS API call, outside any transaction ---
        client = acs_client.AcsClient()
        result = client.issue_pickup_list(pickup_date=the_date.isoformat())

        pickup_list_no = (result.get("PickupList_No") or "").strip()
        trace.unprinted_acs = list(result.get("Unprinted_Vouchers") or [])
        trace.acs_message = (result.get("Error_Message") or "").strip()
        if not pickup_list_no:
            # Past the candidate guard above there ARE vouchers waiting,
            # so ACS declining to return a PickupList_No is a FAILURE —
            # never "nothing to issue". The manual documents exactly two
            # shapes for this call (URL in ``shipping_acs.client``): a
            # PickupList_No on success, or null + Unprinted_Found > 0
            # with Error_Message and the offending numbers in the table.
            # Treating anything else as a no-op logged one INFO line,
            # returned SUCCESS to Celery, and left the courier with no
            # manifest for 14 days while 8 parcels sat uncollected
            # (silent on 2026-08-27/28/31 and 09-02; only 09-01 raised).
            # ...but ACS may have created the manifest anyway and
            # simply not echoed the number back. Observed in prod on
            # 2026-09-02: THIS call created list 9803819281 over two
            # vouchers at 16:30:01.793 and answered without a
            # PickupList_No. Believing the response left the manifest
            # invisible to us — no row, no shipment linkage — while ACS
            # considered those parcels listed and refused to even print
            # their labels ("Δεν επιτρέπεται εκτύπωση voucher μετά την
            # έκδοση λίστας παραλαβής"). So ask ACS what it actually
            # holds for the date before calling this a failure.
            recovered = cls._adopt_pickup_lists_from_acs(
                client,
                the_date,
                candidates=candidates,
                billing_code=billing_code,
                issued_by_id=issued_by_id,
                issue_response=result,
            )
            if recovered is not None:
                trace.adopted = True
                return recovered

            unprinted_count = result.get("Unprinted_Found")
            unprinted_vouchers = result.get("Unprinted_Vouchers") or []
            acs_message = (result.get("Error_Message") or "").strip()
            # Name the candidates, don't just count them. ACS can refuse
            # with Unprinted_Found=0 and an empty Error_Message — it did
            # on 2026-09-10 and 09-11 — and then the count alone says
            # nothing about WHICH parcel is holding up the manifest.
            # Finding that out meant re-running this query by hand
            # against production; the log should simply carry it.
            blocked = [
                f"{voucher_no} (order #{order_id})"
                for _id, voucher_no, _printed, order_id, _at, _ev, _md in (
                    candidate_rows
                )
            ]

            # An "empty day" is not a failure. This call takes a DATE and
            # no voucher list — ACS picks the vouchers itself, scoped by
            # Pickup_Date, so vouchers minted on earlier days are simply
            # not eligible (Phase 3 below records the same finding: on
            # 2026-09-02 it listed 2 of 9 candidates). The manual
            # documents a null PickupList_No with Unprinted_Found=0 and
            # an empty Error_Message as exactly that: nothing eligible
            # for the date.
            #
            # Our candidate query is therefore only a pre-flight. When
            # every row it returns is a voucher ACS will never collect —
            # no tracking event at all, older than the staleness
            # threshold — ACS is right and we have nothing to issue.
            # Raising there cost two business days of red Celery tasks
            # over a single dead voucher (#162, minted 2026-09-01) while
            # no parcel was actually waiting. Those rows are already
            # reported by ``check_stale_acs_shipments``, which is the
            # task that owns them; this one just declines to duplicate
            # the alarm. A single live candidate still makes it a
            # failure, because then something WAS waiting.
            #
            # ``created_at`` dates the ROW, not the voucher, and
            # ``reset_shipment_for_remint`` leaves it alone — so a
            # cancelled order re-minted today keeps an old created_at,
            # and if its previous voucher never scanned it would look
            # dead the moment it was issued. That reset does record
            # ``metadata["previous_vouchers"]``, so a re-minted row is
            # never classified dead and its refusals stay loud. (The
            # honest model is a voucher_minted_at column, which would
            # also fix the same created_at fallback in
            # check_stale_acs_shipments; this guard needs no migration
            # and covers rows that were re-minted before it existed.)
            stale_days = getattr(settings, "ACS_STALE_SHIPMENT_DAYS", 3)
            stale_cutoff = timezone.now() - timedelta(days=stale_days)
            dead = [
                f"{voucher_no} (order #{order_id})"
                for (
                    _id,
                    voucher_no,
                    _printed,
                    order_id,
                    created_at,
                    ev_at,
                    metadata,
                ) in candidate_rows
                if ev_at is None
                and created_at < stale_cutoff
                and not (metadata or {}).get("previous_vouchers")
            ]
            if len(dead) == len(candidate_rows) and not unprinted_count:
                logger.warning(
                    "ACS_Issue_Pickup_List had nothing eligible for date=%s: "
                    "all %s candidate voucher(s) %s are dead (no tracking "
                    "event, older than %s days). Not a failure — no parcel "
                    "is waiting. check_stale_acs_shipments reports these.",
                    the_date,
                    len(dead),
                    dead,
                    stale_days,
                )
                return None
            if unprinted_count or unprinted_vouchers:
                # The documented refusal (the ACS manual,
                # ACS_Issue_Pickup_List: ``PickupList_No: null`` with
                # ``Unprinted_Found > 0`` and the voucher numbers in the
                # table rows). A normal business outcome with one fix —
                # print the named labels and issue again — so it gets
                # its own type for the task to report, not a failure.
                logger.warning(
                    "ACS_Issue_Pickup_List refused date=%s: %s unprinted "
                    "voucher(s) %s among candidates %s: %r",
                    the_date,
                    unprinted_count,
                    unprinted_vouchers,
                    blocked,
                    acs_message,
                )
                raise AcsUnprintedVouchersError(
                    alias="ACS_Issue_Pickup_List",
                    error_message=acs_message
                    or f"ACS rejected {unprinted_count} unprinted voucher(s).",
                    raw=result,
                )
            if len(unprinted_locally) == len(candidate_rows):
                trace.silent = True
                # The same refusal, answered silently. Observed in prod
                # (voucher 9818420312 on 2026-10-22 / 10-23, voucher
                # 9819787972 on 10-27 / 10-28): the first run named the
                # unprinted voucher (the documented shape above); when it
                # stayed unprinted into a later day ACS stopped naming it
                # and answered ``PickupList_No: null``, ``Unprinted_Found:
                # 0``, no message, no table. Reconciliation above found no
                # manifest, and every candidate is unprinted on our side,
                # so the cause is known and has the same single fix. Name
                # our own unprinted vouchers in the response the task
                # reads. One locally printed candidate would make the
                # silence unexplained, so that case falls through to the
                # ERROR below.
                logger.warning(
                    "ACS_Issue_Pickup_List issued no list for date=%s and "
                    "did not name the unprinted voucher(s); every candidate "
                    "is unprinted locally, treating it as the unprinted "
                    "refusal: %s",
                    the_date,
                    unprinted_locally,
                )
                raise AcsUnprintedVouchersError(
                    alias="ACS_Issue_Pickup_List",
                    error_message=acs_message,
                    raw={**result, "Unprinted_Vouchers": unprinted_locally},
                )
            logger.error(
                "ACS_Issue_Pickup_List issued no list for date=%s with %s "
                "candidate voucher(s) %s: unprinted_found=%s "
                "unprinted_vouchers=%s error_message=%r raw=%r",
                the_date,
                len(candidates),
                blocked,
                unprinted_count,
                unprinted_vouchers,
                acs_message,
                result,
            )
            if not acs_message:
                acs_message = (
                    f"ACS returned no PickupList_No for {the_date} with "
                    f"{len(candidates)} candidate voucher(s)."
                )
            raise AcsAPIError(
                alias="ACS_Issue_Pickup_List",
                error_message=acs_message,
                raw=result,
            )

        # --- Phase 3: persist atomically; re-confirm under lock ---
        # Link only what ACS actually put on the manifest. ACS scopes the
        # list by Pickup_Date, so vouchers minted on earlier days are
        # simply not covered: on 2026-09-02 it listed 2 of the 9
        # candidates. Linking every candidate would file seven parcels
        # under a manifest the courier never received them on, and would
        # hide them from the next run, which is the one that could still
        # get them collected.
        listed = cls._vouchers_on_list(client, pickup_list_no, the_date)
        if listed is None:
            logger.warning(
                "Could not read the membership of manifest %s — linking all "
                "%s candidate(s); verify in the ACS portal.",
                pickup_list_no,
                len(candidates),
            )
            shipment_ids = candidates
        else:
            shipment_ids = list(
                AcsShipment.objects.filter(
                    id__in=candidates, voucher_no__in=listed
                ).values_list("id", flat=True)
            )
            left_behind = len(candidates) - len(shipment_ids)
            if left_behind:
                logger.warning(
                    "ACS manifest %s covers %s of %s candidate voucher(s) "
                    "for %s — %s still unlisted and will not be collected "
                    "until a list is issued for their own pickup date.",
                    pickup_list_no,
                    len(shipment_ids),
                    len(candidates),
                    the_date,
                    left_behind,
                )

        return cls._link_pickup_list(
            pickup_list_no=pickup_list_no,
            shipment_ids=shipment_ids,
            listed_vouchers=listed,
            billing_code=billing_code,
            issued_by_id=issued_by_id,
            metadata={"issue_response": result, "acs_vouchers": listed},
        )

    @classmethod
    def _vouchers_on_list(
        cls, client: acs_client.AcsClient, pickup_list_no: str, the_date: date
    ) -> list[str] | None:
        """Voucher numbers ACS reports on ``pickup_list_no``.

        ``None`` means the question could not be answered — callers must
        treat that as "unknown", never as "empty", or they would unlink
        a manifest's entire contents on a transient ACS error.
        """
        try:
            return client.get_pickup_list_vouchers(
                pickup_list_no=pickup_list_no,
                pickup_date=the_date.isoformat(),
            )
        except AcsError:
            logger.exception(
                "ACS_Pickup_List_Display_Voucher failed for list %s",
                pickup_list_no,
            )
            return None

    @classmethod
    def _link_pickup_list(
        cls,
        *,
        pickup_list_no: str,
        shipment_ids: list[int],
        listed_vouchers: list[str] | None,
        billing_code: str | None,
        issued_by_id: int | None,
        metadata: dict,
    ) -> AcsPickupList:
        """Persist one manifest and attach the shipments it covers.

        Re-confirms membership under ``select_for_update`` (still on no
        pickup list, and still holding one of ``listed_vouchers`` when
        ACS reported them) so a concurrent run cannot double-link a
        shipment and a concurrent replace cannot attach a shipment whose
        voucher moved off the manifest. Keyed on the unique
        ``pickup_list_no`` so adopting a manifest we already know about
        is idempotent.
        """
        billing = (
            billing_code or tenant_credentials.acs_credentials()["billing_code"]
        )
        with transaction.atomic():
            candidates_qs = AcsShipment.objects.select_for_update().filter(
                id__in=shipment_ids, pickup_list__isnull=True
            )
            if listed_vouchers is not None:
                candidates_qs = candidates_qs.filter(
                    voucher_no__in=listed_vouchers
                )
            confirmed = list(candidates_qs.values_list("id", flat=True))
            pickup_list, created = AcsPickupList.objects.get_or_create(
                pickup_list_no=pickup_list_no,
                defaults={
                    "issued_at": timezone.now(),
                    "issued_by_id": issued_by_id,
                    "billing_code": billing,
                    "voucher_count": len(confirmed),
                    "metadata": metadata,
                },
            )
            if confirmed:
                AcsShipment.objects.filter(id__in=confirmed).update(
                    pickup_list=pickup_list
                )
                if not created:
                    pickup_list.voucher_count += len(confirmed)
                    pickup_list.save(
                        update_fields=["voucher_count", "updated_at"]
                    )

        return pickup_list

    @classmethod
    def _adopt_pickup_lists_from_acs(
        cls,
        client: acs_client.AcsClient,
        the_date: date,
        *,
        candidates: list[int],
        billing_code: str | None,
        issued_by_id: int | None,
        issue_response: dict,
    ) -> AcsPickupList | None:
        """Adopt a manifest ACS holds but did not report back.

        Returns the newest manifest adopted, or ``None`` when ACS has
        none for the date — in which case the caller is right to treat
        the issue as failed. Never raises: a reconciliation that cannot
        reach ACS must not mask the original failure.
        """
        try:
            lists = client.get_pickup_lists(pickup_date=the_date.isoformat())
        except AcsError:
            logger.exception(
                "ACS_Get_Pickup_Lists failed while reconciling %s", the_date
            )
            return None

        adopted: AcsPickupList | None = None
        for row in lists:
            number = str(row.get("PickupList_No") or "").strip()
            if not number:
                continue
            vouchers = cls._vouchers_on_list(client, number, the_date)
            if vouchers is None:
                continue
            shipment_ids = list(
                AcsShipment.objects.filter(
                    id__in=candidates, voucher_no__in=vouchers
                ).values_list("id", flat=True)
            )
            logger.warning(
                "Adopted ACS pickup list %s for %s that the issue response "
                "did not report: acs_vouchers=%s linking=%s shipment(s)",
                number,
                the_date,
                vouchers,
                len(shipment_ids),
            )
            adopted = cls._link_pickup_list(
                pickup_list_no=number,
                shipment_ids=shipment_ids,
                listed_vouchers=vouchers,
                billing_code=billing_code,
                issued_by_id=issued_by_id,
                metadata={
                    "issue_response": issue_response,
                    "adopted_from": "ACS_Get_Pickup_Lists",
                    "acs_vouchers": vouchers,
                },
            )
        return adopted
