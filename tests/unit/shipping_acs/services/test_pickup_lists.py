"""The daily ACS pickup list."""

from __future__ import annotations

import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from order.enum.status import OrderStatus, PaymentStatus
from shipping_acs import client as acs_client
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsError,
    AcsUnprintedVouchersError,
)
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsPickupList, AcsShipment
from shipping_acs.services.pickup_lists import AcsPickupLists
from tests.utils.orders import courier_cash_order

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# issue_daily_pickup_list
# ---------------------------------------------------------------------------


class TestIssueDailyPickupList:
    def test_no_candidates_returns_none(self, acs_client_mock):
        result = AcsPickupLists.issue_daily_pickup_list()
        assert result is None

    def test_creates_pickup_list_and_links_shipments(self, acs_client_mock):

        order_a = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        order_b = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(
            order=order_a,
            voucher_no="7227891111",
            shipment_state=AcsShipmentState.NEW,
        )
        AcsShipmentFactory(
            order=order_b,
            voucher_no="7227891222",
            shipment_state=AcsShipmentState.NEW,
        )

        result = AcsPickupLists.issue_daily_pickup_list()
        assert result is not None
        assert result.pickup_list_no == "9999000111"
        assert result.voucher_count == 2

        for shipment in AcsShipment.objects.filter(
            voucher_no__in=["7227891111", "7227891222"]
        ):
            assert shipment.pickup_list_id == result.id

    def test_links_only_the_vouchers_acs_put_on_the_manifest(self, monkeypatch):
        # ACS scopes a manifest by Pickup_Date, so vouchers minted on
        # earlier days are not covered: on 2026-09-02 it listed 2 of 9
        # candidates. Linking every candidate would file the other seven
        # under a manifest the courier never received them on, and hide
        # them from the run that could still get them collected.
        today = self._candidate("7227891111")
        straggler = self._candidate("7227899999")
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": "9803819281",
                "Unprinted_Found": 0,
                "Error_Message": "",
            },
            vouchers={"9803819281": ["7227891111"]},
        )

        result = AcsPickupLists.issue_daily_pickup_list()
        assert result is not None

        assert result.pickup_list_no == "9803819281"
        today.refresh_from_db()
        straggler.refresh_from_db()
        assert today.pickup_list_id == result.id
        assert straggler.pickup_list_id is None
        assert result.voucher_count == 1

    def test_links_every_candidate_when_membership_is_unreadable(
        self, monkeypatch
    ):
        # A transient failure of the membership call must not be read as
        # "the manifest is empty" — that would leave a real manifest with
        # nothing attached.

        shipment = self._candidate("7227891111")

        class _NoDisplayClient:
            billing_code = "TEST_BILLING"

            def issue_pickup_list(self, *, pickup_date):
                return {
                    "PickupList_No": "9803819281",
                    "Unprinted_Found": 0,
                    "Error_Message": "",
                }

            def get_pickup_list_vouchers(self, *, pickup_list_no, pickup_date):
                raise AcsError("display voucher unavailable")

        monkeypatch.setattr(acs_client, "AcsClient", _NoDisplayClient)

        result = AcsPickupLists.issue_daily_pickup_list()
        assert result is not None

        shipment.refresh_from_db()
        assert shipment.pickup_list_id == result.id

    def test_skips_when_single_flight_lock_held(self, acs_client_mock):
        # When another run (beat vs. admin "issue now") already holds the
        # lock, issue is skipped (returns None) and the unlocked body —
        # which makes the ACS_Issue_Pickup_List call — never runs, so the
        # manifest is not double-issued.

        with (
            patch(
                "shipping_acs.services.pickup_lists.AcsPickupLists._issue_pickup_list_unlocked"
            ) as mock_unlocked,
            patch("django.core.cache.cache.add", return_value=False),
        ):
            result = AcsPickupLists.issue_daily_pickup_list()

        assert result is None
        mock_unlocked.assert_not_called()

    # -- Failure surfacing -------------------------------------------------
    #
    # Regression guard for the 2026-08-20 → 09-03 outage: with candidate
    # vouchers waiting, ACS returning no PickupList_No was logged as an
    # INFO "assuming nothing to issue" and reported to Celery as SUCCESS.
    # No pickup list was issued for 14 days and 8 parcels sat uncollected
    # while every dashboard stayed green.

    def _client_returning(
        self,
        monkeypatch,
        payload,
        lists=None,
        vouchers=None,
        lists_error=False,
    ):

        class _RefusingClient:
            billing_code = "TEST_BILLING"

            def issue_pickup_list(self, *, pickup_date):
                return payload

            def get_pickup_lists(self, *, pickup_date):
                if lists_error:
                    raise AcsError("ACS unreachable")
                return lists or []

            def get_pickup_list_vouchers(self, *, pickup_list_no, pickup_date):
                return (vouchers or {}).get(pickup_list_no, [])

        monkeypatch.setattr(acs_client, "AcsClient", _RefusingClient)

    def _candidate(self, voucher_no, printed_at=None):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        return AcsShipmentFactory(
            order=order,
            voucher_no=voucher_no,
            shipment_state=AcsShipmentState.NEW,
            label_printed_at=printed_at,
        )

    def test_raises_when_acs_issues_no_list_despite_candidates(
        self, monkeypatch
    ):
        self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError) as exc_info:
            AcsPickupLists.issue_daily_pickup_list()

        # No ACS message to quote, so the fallback has to carry enough to
        # act on: which date, and how many vouchers went unclaimed.
        assert "no PickupList_No" in str(exc_info.value)
        assert "1 candidate voucher(s)" in str(exc_info.value)

    def test_the_refusal_log_names_the_blocking_voucher_and_order(
        self, monkeypatch, caplog
    ):
        """A count is not enough to act on.

        ACS refused on 2026-09-10 and 09-11 with Unprinted_Found=0 and an
        empty Error_Message. The log said "1 candidate voucher(s)" and
        nothing more, so working out WHICH parcel was holding up the
        manifest meant re-running the candidate query by hand against
        production. The voucher and its order are right there in the
        query the method already ran.
        """

        shipment = self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with (
            caplog.at_level(
                logging.ERROR, logger="shipping_acs.services.pickup_lists"
            ),
            pytest.raises(AcsAPIError),
        ):
            AcsPickupLists.issue_daily_pickup_list()

        logged = " | ".join(
            r.getMessage()
            for r in caplog.records
            if r.name == "shipping_acs.services.pickup_lists"
        )
        assert "7227891111" in logged, (
            "the refusal log does not name the voucher that blocked the "
            "manifest — the count alone cannot be acted on"
        )
        assert f"order #{shipment.order_id}" in logged

    # -- The silent form of the unprinted refusal --------------------------
    #
    # Production: voucher 9818420312 (2026-10-22 named, 10-23 silent) and
    # 9819787972 (10-27 named, 10-28 silent). Once a voucher stays
    # unprinted into a later day ACS stops naming it and answers with the
    # empty shape. It is still the unprinted refusal.

    _SILENT = {
        "PickupList_No": None,
        "Unprinted_Found": 0,
        "Error_Message": None,
        "Unprinted_Vouchers": [],
    }

    def test_silent_shape_with_every_candidate_unprinted_is_the_refusal(
        self, monkeypatch, caplog
    ):

        a = self._candidate("7227891111")
        b = self._candidate("7227892222")
        self._client_returning(monkeypatch, dict(self._SILENT))

        with (
            caplog.at_level(
                logging.INFO, logger="shipping_acs.services.pickup_lists"
            ),
            pytest.raises(AcsUnprintedVouchersError) as exc_info,
        ):
            AcsPickupLists.issue_daily_pickup_list()

        assert sorted(exc_info.value.raw["Unprinted_Vouchers"]) == [
            a.voucher_no,
            b.voucher_no,
        ]
        levels = {
            r.levelno
            for r in caplog.records
            if r.name == "shipping_acs.services.pickup_lists"
            and "did not name" in r.getMessage()
        }
        assert levels == {logging.WARNING}
        assert not [
            r
            for r in caplog.records
            if r.name.startswith("shipping_acs.services.")
            and r.levelno >= logging.ERROR
        ]

    def test_silent_shape_with_one_printed_candidate_stays_loud(
        self, monkeypatch, caplog
    ):

        self._candidate("7227891111")
        self._candidate("7227892222", printed_at=timezone.now())
        self._client_returning(monkeypatch, dict(self._SILENT))

        with (
            caplog.at_level(
                logging.WARNING, logger="shipping_acs.services.pickup_lists"
            ),
            pytest.raises(AcsAPIError) as exc_info,
        ):
            AcsPickupLists.issue_daily_pickup_list()

        assert not isinstance(exc_info.value, AcsUnprintedVouchersError)
        assert any(
            r.levelno == logging.ERROR
            and r.name == "shipping_acs.services.pickup_lists"
            for r in caplog.records
        )

    def test_documented_refusal_still_names_acs_vouchers(self, monkeypatch):
        self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": None,
                "Unprinted_Found": 1,
                "Unprinted_Vouchers": ["9800000009"],
                "Error_Message": "ACS refused",
            },
        )

        with pytest.raises(AcsUnprintedVouchersError) as exc_info:
            AcsPickupLists.issue_daily_pickup_list()

        assert exc_info.value.raw["Unprinted_Vouchers"] == ["9800000009"]

    def test_a_day_of_only_dead_vouchers_is_a_noop_not_a_failure(
        self, monkeypatch, caplog
    ):
        """ACS is right when it says nothing is eligible.

        The call takes a DATE and no voucher list — ACS chooses the
        vouchers, scoped by Pickup_Date. A voucher minted days ago and
        never scanned is not eligible for today's list and never will
        be, so a null PickupList_No with Unprinted_Found=0 is the
        documented "nothing eligible" answer, not a refusal.

        Production 2026-09-10 and 09-11: the only candidate was voucher
        9803334192 (minted 09-01, never scanned). Treating that as a
        failure produced two days of red Celery tasks and an alert email
        over a parcel that did not exist. ``check_stale_acs_shipments``
        already owns dead rows like it.
        """

        dead = self._candidate("9803334192", printed_at=timezone.now())
        AcsShipment.objects.filter(pk=dead.pk).update(
            created_at=timezone.now() - timedelta(days=9), last_event_at=None
        )
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with caplog.at_level(
            logging.WARNING, logger="shipping_acs.services.pickup_lists"
        ):
            result = AcsPickupLists.issue_daily_pickup_list()

        assert result is None, (
            "a day whose only candidate is a voucher ACS will never "
            "collect raised instead of doing nothing"
        )
        logged = " | ".join(
            r.getMessage()
            for r in caplog.records
            if r.name == "shipping_acs.services.pickup_lists"
        )
        assert "9803334192" in logged, (
            "the no-op has to name the dead voucher, or the reason the "
            "manifest is empty is invisible"
        )
        assert f"order #{dead.order_id}" in logged

    def test_a_reminted_voucher_is_never_treated_as_dead(self, monkeypatch):
        """``created_at`` dates the row, not the voucher.

        ``reset_shipment_for_remint`` clears ``voucher_no`` and leaves
        ``created_at`` untouched, so an order cancelled weeks ago and
        re-minted today carries an old row date. If its previous voucher
        never scanned, ``last_event_at`` is still NULL — the brand-new
        voucher would look dead on the day it was issued and its refusal
        would be swallowed. The reset records the old number in
        ``metadata["previous_vouchers"]``; that is the signal.
        """
        reminted = self._candidate("9806718073", printed_at=timezone.now())
        AcsShipment.objects.filter(pk=reminted.pk).update(
            created_at=timezone.now() - timedelta(days=30),
            last_event_at=None,
            metadata={"previous_vouchers": ["9803334192"]},
        )
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError):
            AcsPickupLists.issue_daily_pickup_list()

    def test_one_live_candidate_still_makes_a_refusal_a_failure(
        self, monkeypatch
    ):
        """The suppression above must not swallow a real problem.

        A live voucher among the dead ones means a parcel IS waiting, so
        ACS declining to issue is a failure that has to be raised.
        """
        dead = self._candidate("9803334192", printed_at=timezone.now())
        AcsShipment.objects.filter(pk=dead.pk).update(
            created_at=timezone.now() - timedelta(days=9), last_event_at=None
        )
        self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError):
            AcsPickupLists.issue_daily_pickup_list()

    def test_a_recent_voucher_with_no_tracking_yet_is_not_dead(
        self, monkeypatch
    ):
        """Staleness is what makes a voucher dead, not a missing scan.

        A voucher minted this morning has no tracking event either. If
        that counted as dead, the very first refusal of a real parcel
        would be silently swallowed.
        """
        self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError):
            AcsPickupLists.issue_daily_pickup_list()

    def test_raises_with_acs_message_and_offending_voucher_numbers(
        self, monkeypatch
    ):
        self._candidate("7227891111")
        self._candidate("7227891222")
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": None,
                "Unprinted_Found": 2,
                "Error_Message": "Αδύνατη η έκδοση λίστας παραλαβής.",
                "Unprinted_Vouchers": ["7227891111", "7227891222"],
            },
        )

        with pytest.raises(AcsUnprintedVouchersError) as exc_info:
            AcsPickupLists.issue_daily_pickup_list()

        error = exc_info.value
        assert "Αδύνατη η έκδοση" in str(error)
        # The raw envelope must survive onto the exception: the voucher
        # numbers are the only actionable part of ACS's rejection.
        assert error.raw["Unprinted_Vouchers"] == [
            "7227891111",
            "7227891222",
        ]

    def test_a_refusal_naming_nothing_unprinted_is_a_plain_api_error(
        self, monkeypatch
    ):
        """Only the documented unprinted refusal gets its own type — the
        daily task reports it as a status. Anything else must still be
        an ordinary ``AcsAPIError`` so the task keeps failing on it."""
        self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError) as exc_info:
            AcsPickupLists.issue_daily_pickup_list()

        assert not isinstance(exc_info.value, AcsUnprintedVouchersError)

    def test_no_pickup_list_row_is_created_on_refusal(self, monkeypatch):

        shipment = self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {"PickupList_No": "", "Unprinted_Found": 1, "Error_Message": "no"},
        )

        with pytest.raises(AcsAPIError):
            AcsPickupLists.issue_daily_pickup_list()

        assert not AcsPickupList.objects.exists()
        shipment.refresh_from_db()
        assert shipment.pickup_list_id is None

    def test_warns_which_candidates_are_unprinted_before_calling_acs(
        self, monkeypatch, caplog
    ):

        self._candidate("7227891111")
        self._candidate("7227891222", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": "9999000111",
                "Unprinted_Found": 0,
                "Error_Message": "",
            },
        )

        with caplog.at_level(
            logging.WARNING, logger="shipping_acs.services.pickup_lists"
        ):
            AcsPickupLists.issue_daily_pickup_list()

        warnings = [
            r.getMessage()
            for r in caplog.records
            if "label_printed_at" in r.getMessage()
        ]
        assert len(warnings) == 1
        # Names the unprinted one and only that one.
        assert "7227891111" in warnings[0]
        assert "7227891222" not in warnings[0]

    # -- Reconciliation ----------------------------------------------------
    #
    # Prod 2026-09-02: the 16:30 call CREATED list 9803819281 over two
    # vouchers and answered without a PickupList_No. Believing the
    # response left the manifest invisible — no row, no linkage — while
    # ACS refused to print those vouchers because they were already
    # listed. The response is not the only source of truth; ACS's own
    # records are.

    def test_adopts_a_manifest_acs_created_but_did_not_report(
        self, monkeypatch
    ):

        listed = self._candidate("7227891111")
        untouched = self._candidate("7227899999")
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
            lists=[{"PickupList_No": "9803819281", "List_Vouchers_Count": 1}],
            vouchers={"9803819281": ["7227891111"]},
        )

        result = AcsPickupLists.issue_daily_pickup_list()

        assert result is not None
        assert result.pickup_list_no == "9803819281"
        assert AcsPickupList.objects.count() == 1
        assert result.metadata["adopted_from"] == "ACS_Get_Pickup_Lists"

        # Only the voucher ACS actually listed gets attached.
        listed.refresh_from_db()
        untouched.refresh_from_db()
        assert listed.pickup_list_id == result.id
        assert untouched.pickup_list_id is None

    def test_adoption_is_idempotent_across_runs(self, monkeypatch):

        self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
            lists=[{"PickupList_No": "9803819281", "List_Vouchers_Count": 1}],
            vouchers={"9803819281": ["7227891111"]},
        )

        first = AcsPickupLists.issue_daily_pickup_list()
        assert first is not None
        # Second run: the shipment is already linked, so it is no longer a
        # candidate — the run stops at the guard and must neither
        # duplicate the manifest row nor double-count its vouchers.
        second = AcsPickupLists.issue_daily_pickup_list()

        assert second is None
        assert AcsPickupList.objects.count() == 1
        first.refresh_from_db()
        assert first.voucher_count == 1

    def test_raises_when_acs_holds_no_manifest_either(self, monkeypatch):
        self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
            lists=[],
        )

        with pytest.raises(AcsAPIError):
            AcsPickupLists.issue_daily_pickup_list()

    def test_unreachable_reconciliation_does_not_mask_the_failure(
        self, monkeypatch
    ):
        self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": None,
                "Unprinted_Found": 1,
                "Error_Message": "Unprinted vouchers found.",
            },
            lists_error=True,
        )

        with pytest.raises(AcsAPIError) as exc_info:
            AcsPickupLists.issue_daily_pickup_list()
        assert "Unprinted vouchers found" in str(exc_info.value)
