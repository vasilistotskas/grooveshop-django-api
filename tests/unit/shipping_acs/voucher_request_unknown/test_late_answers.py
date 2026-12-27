"""A late answer from ACS, after staff adopted or resolved the check."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import DatabaseError, transaction
from django.utils import timezone

from order.enum.status import OrderStatus
from order.models.order import Order
from shipping_acs.attention import unrecognised_vouchers
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsRetryableError,
    AcsVoucherRequestUnknownError,
    AcsVoucherResolutionError,
)
from shipping_acs.models import AcsShipment, AcsUnrecognisedVoucher
from shipping_acs.models.unrecognised_voucher import (
    AcsUnrecognisedVoucherResolution,
    AcsUnrecognisedVoucherSource,
)
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.services.unrecognised import AcsUnrecognisedVouchers
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from tests.unit.shipping_acs.voucher_request_unknown import support

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestALateAnswer:
    """Review of #626, finding 1: worker A waits on ACS past the claim's
    TTL, worker B finds the claim expired and records the unknown
    outcome, then A's answer arrives with the voucher."""

    def test_the_late_voucher_is_saved_and_resolves_the_unknown_outcome(
        self, acs, sent, monkeypatch
    ):
        acs.first_error = None
        shipment = support.new_shipment()

        def answer_after_worker_b_gave_up(self, params, *, request_id):
            support.Acs.creates.append(params)
            support.worker_b_finds_the_claim_expired(shipment)
            return {"Voucher_No": support.V1, "Error_Message": ""}

        monkeypatch.setattr(
            support.Acs, "create_voucher", answer_after_worker_b_gave_up
        )

        AcsVoucherMinting.create_voucher_for_order(shipment.order)

        shipment.refresh_from_db()
        assert shipment.voucher_no == support.V1
        assert shipment.voucher_request_unknown_at is None
        assert "late answer" in shipment.history.first().history_change_reason
        assert any(
            "late answer" in note for note in support.notes(shipment.order_id)
        )

    def test_saving_a_voucher_resolves_the_row_acs_named_for_it(
        self, acs, sent
    ):
        """Review finding 3: ACS named our own voucher while the mint was
        between its request and its save."""
        acs.first_error = None
        AcsUnrecognisedVoucher.objects.create(
            voucher_no=support.V2,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )
        shipment = support.new_shipment()

        AcsVoucherMinting.create_voucher_for_order(shipment.order)

        row = AcsUnrecognisedVoucher.objects.get(voucher_no=support.V2)
        assert row.resolution == AcsUnrecognisedVoucherResolution.ADOPTED
        assert row.shipment_id == shipment.pk


class TestALateAnswerAfterStaffAdopted:
    """Both vouchers stay accounted for: one on the shipment, the other
    deleted at ACS or recorded as an orphan."""

    def _late_answer_after_adopt(self, acs, monkeypatch):
        acs.first_error = None
        shipment = support.new_shipment()

        def answer_after_staff_adopted(self, params, *, request_id):
            support.Acs.creates.append(params)
            support.worker_b_finds_the_claim_expired(shipment)
            support.Acs.summaries[support.V1] = {
                "voucher_no": support.V1,
                "recipient": support.as_acs_prints_it(shipment.order),
            }
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)
            return {"Voucher_No": support.V2, "Error_Message": ""}

        monkeypatch.setattr(
            support.Acs, "create_voucher", answer_after_staff_adopted
        )
        AcsVoucherMinting.create_voucher_for_order(shipment.order)
        shipment.refresh_from_db()
        return shipment

    def test_the_late_voucher_is_deleted_at_acs(self, acs, sent, monkeypatch):
        shipment = self._late_answer_after_adopt(acs, monkeypatch)

        assert shipment.voucher_no == support.V1
        assert acs.deleted == [support.V2]

    def test_a_late_voucher_acs_will_not_delete_is_kept_as_an_orphan(
        self, acs, sent, monkeypatch
    ):
        acs.delete_error = AcsAPIError(
            alias="ACS_Delete_Voucher", error_message="refused"
        )

        shipment = self._late_answer_after_adopt(acs, monkeypatch)

        assert shipment.voucher_no == support.V1
        assert shipment.metadata["orphan_vouchers"] == [support.V2]


class TestALateAnswerAfterStaffResolvedTheCheck:
    """Worker A's request outlives its claim; another worker records the
    outcome as unknown; staff resolve the check (request again, or close
    for a canceled order), possibly after deleting A's voucher in the ACS
    portal; then A's answer arrives. The check is over, so the answer must
    not become the shipment's voucher: it may be dead at ACS, and a
    request-again mint is about to bring the voucher the order uses."""

    def _late_answer(self, acs, monkeypatch, resolve):
        acs.first_error = None
        shipment = support.new_shipment()

        def answer_after_staff_resolved(self, params, *, request_id):
            support.Acs.creates.append(params)
            # Worker B found A's claim expired: unknown outcome.
            support.worker_b_finds_the_claim_expired(shipment)
            resolve(shipment)
            return {"Voucher_No": support.V1, "Error_Message": ""}

        monkeypatch.setattr(
            support.Acs, "create_voucher", answer_after_staff_resolved
        )
        AcsVoucherMinting.create_voucher_for_order(shipment.order)
        shipment.refresh_from_db()
        return shipment

    @staticmethod
    def _request_again(shipment):
        with patch(
            "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
        ):
            AcsMintClaims.request_voucher_again(
                shipment,
                user=None,
                note="Nothing in the ACS portal.",
                parcel_here=False,
            )

    @staticmethod
    def _mint_c_claims(shipment) -> str:
        """Mint C's Phase 1, through the code that stamps the claim."""

        with transaction.atomic():
            locked = (
                AcsShipment.objects.select_for_update()
                .select_related("order")
                .get(pk=shipment.pk)
            )
            AcsMintClaims._claim_mint(
                locked.order, locked, locked.metadata or {}
            )
        return AcsShipment.objects.get(pk=shipment.pk).metadata[
            "mint_started_at"
        ]

    def test_after_request_again_the_late_voucher_is_not_saved(
        self, acs, sent, monkeypatch, caplog
    ):
        c_claim = {}

        def request_again(shipment):
            self._request_again(shipment)
            c_claim["stamp"] = self._mint_c_claims(shipment)

        with caplog.at_level("WARNING", logger="shipping_acs.services.minting"):
            shipment = self._late_answer(acs, monkeypatch, request_again)

        [record] = [
            r
            for r in caplog.records
            if getattr(r, "phase", None) == "phase3_stale_answer"
        ]
        message = record.getMessage()
        assert "after staff resolved the voucher check" in message
        assert support.V1 in message
        assert "None" not in message
        assert record.voucher_no == support.V1

        assert shipment.voucher_no is None
        assert acs.deleted == [support.V1]
        # C's claim is C's: A's answer must not release it.
        assert shipment.metadata["mint_started_at"] == c_claim["stamp"]

    def test_after_request_again_a_voucher_acs_will_not_delete_is_an_orphan(
        self, acs, sent, monkeypatch
    ):
        acs.delete_error = AcsAPIError(
            alias="ACS_Delete_Voucher", error_message="not found"
        )
        c_claim = {}

        def request_again(shipment):
            self._request_again(shipment)
            c_claim["stamp"] = self._mint_c_claims(shipment)

        shipment = self._late_answer(acs, monkeypatch, request_again)

        assert shipment.voucher_no is None
        assert shipment.metadata["orphan_vouchers"] == [support.V1]
        assert shipment.metadata["mint_started_at"] == c_claim["stamp"]

    def test_after_request_again_saved_v2_first_the_late_v1_is_the_duplicate(
        self, acs, sent, monkeypatch, caplog
    ):
        """The other arrival order: C saved V2 before A's V1 came back,
        so V1 takes the duplicate path it always took."""

        def request_again_and_c_saves_v2(shipment):
            self._request_again(shipment)
            AcsShipment.objects.filter(pk=shipment.pk).update(
                voucher_no=support.V2,
                shipment_state=AcsShipmentState.NEW,
                metadata={},
            )

        with caplog.at_level("WARNING", logger="shipping_acs.services.minting"):
            shipment = self._late_answer(
                acs, monkeypatch, request_again_and_c_saves_v2
            )

        assert shipment.voucher_no == support.V2
        assert acs.deleted == [support.V1]
        phases = [getattr(r, "phase", None) for r in caplog.records]
        assert "phase3_duplicate" in phases
        assert "phase3_stale_answer" not in phases

    def test_after_adopting_the_same_number_the_late_answer_changes_nothing(
        self, acs, sent, monkeypatch
    ):
        """Staff adopted V1, and the late answer IS V1: not a duplicate,
        nothing to delete. (Adopting a different number:
        TestALateAnswerAfterStaffAdopted.)"""

        def adopt_v1(shipment):
            support.Acs.summaries[support.V1] = {
                "voucher_no": support.V1,
                "recipient": support.as_acs_prints_it(shipment.order),
            }
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        shipment = self._late_answer(acs, monkeypatch, adopt_v1)

        assert shipment.voucher_no == support.V1
        assert acs.deleted == []
        assert "orphan_vouchers" not in shipment.metadata

    def test_a_voucher_acs_would_not_delete_is_in_the_staff_list_at_once(
        self, acs, sent, monkeypatch
    ):
        """No pickup list needed: the refused delete itself records the
        voucher where staff look (the list and its dashboard counter). A
        later pickup-list naming finds the same row, and staff can delete
        it from there."""

        acs.delete_error = AcsAPIError(
            alias="ACS_Delete_Voucher", error_message="temporarily refused"
        )

        shipment = self._late_answer(
            acs, monkeypatch, lambda s: self._request_again(s)
        )

        assert shipment.metadata["orphan_vouchers"] == [support.V1]
        row = AcsUnrecognisedVoucher.objects.get(voucher_no=support.V1)
        assert row.source == AcsUnrecognisedVoucherSource.REFUSED_DELETE
        assert row.duplicate_of_id == shipment.pk
        assert list(unrecognised_vouchers()) == [row]

        AcsShipment.objects.filter(pk=shipment.pk).update(
            metadata={"orphan_vouchers": [support.V1]}
        )
        AcsUnrecognisedVouchers._raise_unrecognised_vouchers(
            [support.V1], timezone.localdate()
        )
        assert (
            AcsUnrecognisedVoucher.objects.filter(voucher_no=support.V1).count()
            == 1
        )

        acs.delete_error = None
        AcsUnrecognisedVouchers.delete_unrecognised_voucher(
            row, user=None, note="orphan"
        )
        assert acs.deleted == [support.V1]

    def test_after_close_a_voucher_acs_will_not_delete_is_an_orphan(
        self, acs, sent, monkeypatch
    ):
        """Staff deleted V1 in the portal, then closed the check for the
        canceled order: ACS refuses the delete of a dead voucher."""

        acs.delete_error = AcsAPIError(
            alias="ACS_Delete_Voucher", error_message="not found"
        )

        def close(shipment):
            Order.objects.filter(pk=shipment.order_id).update(
                status=OrderStatus.CANCELED
            )
            AcsMintClaims.close_voucher_request(
                shipment, user=None, note="Deleted it in the ACS portal."
            )

        shipment = self._late_answer(acs, monkeypatch, close)

        assert shipment.voucher_no is None
        assert shipment.voucher_request_unknown_at is None
        assert shipment.metadata["orphan_vouchers"] == [support.V1]

    def test_while_still_unknown_the_late_answer_resolves_it(
        self, acs, sent, monkeypatch
    ):
        """Unchanged: nobody resolved the check, so the answer is the
        outcome (TestALateAnswer)."""
        shipment = self._late_answer(acs, monkeypatch, lambda shipment: None)

        assert shipment.voucher_no == support.V1
        assert shipment.voucher_request_unknown_at is None
        assert acs.deleted == []


class TestTheUnknownStateBelongsToARequest:
    """CodeRabbit on the docs PR of #634. R1 is lost (unknown); staff
    request again; R2 is lost too (unknown again); then R1's late answer
    V1 arrives. The unknown state is R2's: V1 must not be saved over it,
    nor clear it, or R2's possible voucher V2 is never checked and the
    order may hold V1 that staff deleted in the portal."""

    def _r1_answers_after_r2_was_lost(self, acs, monkeypatch):
        helper = TestALateAnswerAfterStaffResolvedTheCheck()
        stamps = {}

        def r2_is_lost_too(shipment):
            helper._request_again(shipment)
            stamps["r2"] = helper._mint_c_claims(shipment)
            support.worker_b_finds_the_claim_expired(shipment)

        shipment = helper._late_answer(acs, monkeypatch, r2_is_lost_too)
        return shipment, stamps["r2"]

    def test_a_late_answer_never_resolves_a_later_requests_unknown_state(
        self, acs, sent, monkeypatch
    ):
        shipment, r2_claim = self._r1_answers_after_r2_was_lost(
            acs, monkeypatch
        )

        assert shipment.voucher_no is None
        assert shipment.voucher_request_unknown_at is not None
        assert shipment.metadata["unknown_request"] == r2_claim
        assert acs.deleted == [support.V1]

    def test_an_unknown_state_records_the_request_it_belongs_to(
        self, acs, sent
    ):
        shipment = support.new_shipment()
        with pytest.raises(AcsVoucherRequestUnknownError):
            AcsVoucherMinting.create_voucher_for_order(shipment.order)

        shipment.refresh_from_db()
        sent_under = acs.creates and shipment.metadata["unknown_request"]
        assert sent_under
        assert "mint_started_at" not in shipment.metadata

    @pytest.mark.parametrize("resolve", ["request_again", "close", "adopt"])
    def test_resolving_the_check_forgets_whose_it_was(self, acs, sent, resolve):

        shipment = support.unknown_shipment(acs)
        if resolve == "request_again":
            with patch(
                "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
            ):
                AcsMintClaims.request_voucher_again(
                    shipment, user=None, note="x", parcel_here=False
                )
        elif resolve == "close":
            Order.objects.filter(pk=shipment.order_id).update(
                status=OrderStatus.CANCELED
            )
            AcsMintClaims.close_voucher_request(shipment, user=None, note="x")
        else:
            acs.summaries[support.V1] = {
                "voucher_no": support.V1,
                "recipient": support.as_acs_prints_it(shipment.order),
            }
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is None
        assert "unknown_request" not in shipment.metadata

    def test_an_unknown_state_without_a_recorded_request_is_not_taken(
        self, acs, sent, monkeypatch
    ):
        """Recorded before requests carried an identity: nothing proves
        the late answer is that request's, so it is treated as stale."""
        helper = TestALateAnswerAfterStaffResolvedTheCheck()

        def legacy_unknown(shipment):
            AcsShipment.objects.filter(pk=shipment.pk).update(
                voucher_request_unknown_at=timezone.now(), metadata={}
            )

        shipment = helper._late_answer(acs, monkeypatch, legacy_unknown)

        assert shipment.voucher_no is None
        assert shipment.voucher_request_unknown_at is not None
        assert acs.deleted == [support.V1]

    def test_our_own_recorded_duplicate_is_no_evidence_acs_holds_it(
        self, acs, sent
    ):
        """A row WE recorded because ACS refused our delete says nothing
        about what ACS holds; only a row ACS named on a pickup list does."""

        shipment = support.unknown_shipment(acs)
        AcsUnrecognisedVoucher.objects.create(
            voucher_no=support.V1,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
            source=AcsUnrecognisedVoucherSource.REFUSED_DELETE,
        )

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(
                shipment,
                support.V1,
                user=None,
                confirmed_by_hand="Seen in portal.",
            )


class TestEveryWayIntoTheUnknownStateRecordsTheRequest:
    """Cold review of #647: each real path that turns an expired claim into
    the unknown state records whose claim it was, so that request's OWN
    late answer is then saved, not deleted as stale."""

    def _late_answer_after(self, acs, monkeypatch, expire):
        acs.first_error = None
        shipment = support.new_shipment()

        def answer_after_the_claim_expired(self, params, *, request_id):
            support.Acs.creates.append(params)
            # The request outlived its claim's TTL.
            with patch.object(AcsMintClaims, "_MINT_CLAIM_TTL_SECONDS", 0):
                expire(shipment)
            return {"Voucher_No": support.V1, "Error_Message": ""}

        monkeypatch.setattr(
            support.Acs, "create_voucher", answer_after_the_claim_expired
        )
        AcsVoucherMinting.create_voucher_for_order(shipment.order)
        shipment.refresh_from_db()
        return shipment

    def test_record_expired_claims(self, acs, sent, monkeypatch):
        shipment = self._late_answer_after(
            acs, monkeypatch, lambda s: AcsMintClaims._record_expired_claims()
        )

        assert shipment.voucher_no == support.V1
        assert shipment.voucher_request_unknown_at is None
        assert acs.deleted == []

    def test_phase_1_of_another_mint(self, acs, sent, monkeypatch):
        def another_worker_mints(shipment):
            with pytest.raises(AcsVoucherRequestUnknownError):
                AcsVoucherMinting.create_voucher_for_order(shipment.order)

        shipment = self._late_answer_after(
            acs, monkeypatch, another_worker_mints
        )

        assert shipment.voucher_no == support.V1
        assert acs.deleted == []

    def test_reset_for_remint(self, acs, sent, monkeypatch):
        def canceled_and_reset(shipment):
            AcsShipment.objects.filter(pk=shipment.pk).update(
                shipment_state=AcsShipmentState.CANCELED
            )
            with pytest.raises(AcsVoucherRequestUnknownError):
                AcsVoucherRepairs.reset_shipment_for_remint(shipment)

        shipment = self._late_answer_after(acs, monkeypatch, canceled_and_reset)

        assert shipment.voucher_no == support.V1
        assert acs.deleted == []


class TestAStaleRequestsFailureLeavesTheNextRequestAlone:
    """Cold review of #647: R1's claim expired, staff requested again and
    R2 holds the claim; then R1's own request fails. That failure is R1's:
    it must neither release R2's claim (R2's good answer would then look
    stale and be deleted at ACS) nor mark R2's request unknown."""

    def _r1_fails_after_r2_claimed(self, acs, monkeypatch, failure):
        helper = TestALateAnswerAfterStaffResolvedTheCheck()
        acs.first_error = failure
        shipment = support.new_shipment()
        stamps = {}

        def r1_fails(self, params, *, request_id):
            support.Acs.creates.append(params)
            support.worker_b_finds_the_claim_expired(shipment)
            helper._request_again(shipment)
            stamps["r2"] = helper._mint_c_claims(shipment)
            raise failure

        monkeypatch.setattr(support.Acs, "create_voucher", r1_fails)
        return shipment, stamps

    def test_a_failure_that_never_reached_acs_keeps_r2s_claim(
        self, acs, sent, monkeypatch
    ):
        shipment, stamps = self._r1_fails_after_r2_claimed(
            acs,
            monkeypatch,
            AcsRetryableError(
                alias="ACS_Create_Voucher", error_message="never connected"
            ),
        )

        with pytest.raises(AcsRetryableError):
            AcsVoucherMinting.create_voucher_for_order(shipment.order)

        shipment.refresh_from_db()
        assert shipment.metadata["mint_started_at"] == stamps["r2"]
        assert shipment.voucher_request_unknown_at is None

    def test_a_lost_answer_does_not_mark_r2s_request_unknown(
        self, acs, sent, monkeypatch
    ):
        shipment, stamps = self._r1_fails_after_r2_claimed(
            acs, monkeypatch, support.lost_answer()
        )

        with pytest.raises(AcsVoucherRequestUnknownError):
            AcsVoucherMinting.create_voucher_for_order(shipment.order)

        shipment.refresh_from_db()
        assert shipment.metadata["mint_started_at"] == stamps["r2"]
        assert shipment.voucher_request_unknown_at is None
        # R1's check was resolved (requested again) before its answer was
        # lost: staff are told once that ACS may hold one more voucher
        # (TestAStaleRequestLostAfterTheCheckWasResolved).
        [call] = sent.call_args_list
        assert call.args[0] == "ops.acs_voucher_request_unknown"
        assert call.args[1].after_resolution


class TestAStaleRequestLostAfterTheCheckWasResolved:
    """Second cold pass on #647: R1's claim expired and its unknown state
    was recorded; staff resolved the check (here: requested again, so R2
    holds the claim); then R1's own answer is lost. Staff looked in the
    portal before R1 landed there, so a voucher R1 may have made is known
    to nobody: they are told once, and R2 is left alone."""

    R1 = "2026-11-10T10:00:00+00:00"

    def _unknown_for_r1(self):
        shipment = support.new_shipment()
        AcsShipment.objects.filter(pk=shipment.pk).update(
            metadata={"mint_started_at": self.R1}
        )
        support.worker_b_finds_the_claim_expired(shipment)
        shipment.refresh_from_db()
        assert shipment.metadata["unknown_request"] == self.R1
        return shipment

    def _r1_lost(self, shipment):
        with pytest.raises(AcsVoucherRequestUnknownError):
            AcsMintClaims._voucher_request_lost(
                shipment.order, shipment, support.lost_answer(), self.R1
            )

    def _late_alerts(self, sent):
        return [
            call
            for call in sent.call_args_list
            if call.args[0] == "ops.acs_voucher_request_unknown"
            and call.args[1].after_resolution
        ]

    def test_staff_are_told_once_and_r2_is_saved(self, acs, sent, monkeypatch):
        shipment = self._unknown_for_r1()
        TestALateAnswerAfterStaffResolvedTheCheck._request_again(shipment)
        acs.first_error = None

        def r2_answers_after_r1_was_lost(self, params, *, request_id):
            support.Acs.creates.append(params)
            TestAStaleRequestLostAfterTheCheckWasResolved()._r1_lost(shipment)
            return {"Voucher_No": support.V2, "Error_Message": ""}

        monkeypatch.setattr(
            support.Acs, "create_voucher", r2_answers_after_r1_was_lost
        )

        AcsVoucherMinting.create_voucher_for_order(shipment.order)  # R2

        shipment.refresh_from_db()
        assert shipment.voucher_no == support.V2
        assert acs.deleted == []
        assert len(self._late_alerts(sent)) == 1
        notes = [
            n
            for n in support.notes(shipment.order_id)
            if "one more voucher" in n
        ]
        assert len(notes) == 1

    def test_a_retry_of_the_same_stale_request_alerts_no_more(self, acs, sent):
        shipment = self._unknown_for_r1()
        TestALateAnswerAfterStaffResolvedTheCheck._request_again(shipment)

        self._r1_lost(shipment)
        self._r1_lost(shipment)

        assert len(self._late_alerts(sent)) == 1

    def test_while_its_own_check_is_still_open_nothing_more_is_said(
        self, acs, sent
    ):
        shipment = self._unknown_for_r1()

        self._r1_lost(shipment)

        shipment.refresh_from_db()
        assert shipment.metadata["unknown_request"] == self.R1
        assert sent.call_count == 0


class TestAdoptingOurOwnUndeletableVoucher:
    """Cold review of #647: a voucher recorded on THIS shipment as our own
    unused voucher ACS would not delete. If the tracking summary has
    nothing for it, staff confirm by hand; "ACS does not report it" would
    leave them no way forward."""

    def _recorded(self, shipment, **fields):

        AcsUnrecognisedVoucher.objects.create(
            voucher_no=support.V1,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
            source=AcsUnrecognisedVoucherSource.REFUSED_DELETE,
            **fields,
        )

    def test_without_a_note_the_refusal_asks_for_a_hand_confirmation(
        self, acs, sent
    ):
        shipment = support.unknown_shipment(acs)
        self._recorded(shipment, duplicate_of=shipment)

        with pytest.raises(AcsVoucherResolutionError) as exc_info:
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        message = str(exc_info.value)
        assert "does not report" not in message
        assert "would not delete" in message

    def test_with_a_note_it_is_adopted(self, acs, sent):
        shipment = support.unknown_shipment(acs)
        self._recorded(shipment, duplicate_of=shipment)

        AcsVoucherRepairs.adopt_voucher(
            shipment,
            support.V1,
            user=None,
            confirmed_by_hand="Portal shows it.",
        )

        shipment.refresh_from_db()
        assert shipment.voucher_no == support.V1
        assert shipment.metadata["adopted_voucher"]["confirmed_by"] == "staff"

    def test_another_shipments_undeletable_voucher_is_not_loosened(
        self, acs, sent
    ):
        other = support.new_shipment()
        shipment = support.unknown_shipment(acs)
        self._recorded(shipment, duplicate_of=other)

        with pytest.raises(AcsVoucherResolutionError) as exc_info:
            AcsVoucherRepairs.adopt_voucher(
                shipment,
                support.V1,
                user=None,
                confirmed_by_hand="Portal shows it.",
            )

        assert "does not report" in str(exc_info.value)


class TestARefusedDeleteMeetsAnExistingRow:
    """Migration review of #634: the refused-delete record and a
    pickup-list record of the same voucher. The more specific fact (it is
    our own unused voucher, from this shipment) always wins."""

    def _refused_late_answer(self, acs, monkeypatch):
        helper = TestALateAnswerAfterStaffResolvedTheCheck()
        acs.delete_error = AcsAPIError(
            alias="ACS_Delete_Voucher", error_message="temporarily refused"
        )
        return helper._late_answer(
            acs, monkeypatch, lambda s: helper._request_again(s)
        )

    def _named_first(self, **fields):
        return AcsUnrecognisedVoucher.objects.create(
            voucher_no=support.V1,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
            **fields,
        )

    def test_a_row_the_pickup_list_made_first_learns_where_it_came_from(
        self, acs, sent, monkeypatch
    ):

        row = self._named_first()

        shipment = self._refused_late_answer(acs, monkeypatch)

        row.refresh_from_db()
        assert row.source == AcsUnrecognisedVoucherSource.REFUSED_DELETE
        assert row.duplicate_of_id == shipment.pk
        assert AcsUnrecognisedVoucher.objects.count() == 1

    def test_a_row_staff_marked_checked_is_reopened(
        self, acs, sent, monkeypatch
    ):
        """Staff judged it without knowing it is our own voucher that ACS
        will not delete: it may be live and billed, so it asks again."""
        row = self._named_first(
            resolved_at=timezone.now(),
            resolution=AcsUnrecognisedVoucherResolution.CHECKED,
            resolution_note="Not ours.",
        )

        self._refused_late_answer(acs, monkeypatch)

        row.refresh_from_db()
        assert row.resolved_at is None
        assert row.resolution == ""
        assert row.resolution_note == "Not ours."

    def test_a_row_deleted_at_acs_stays_resolved_with_the_link(
        self, acs, sent, monkeypatch
    ):
        """Deleted at ACS: it is dead, which is also why ACS refuses our
        delete now. Reopening would ask staff to delete it again."""
        row = self._named_first(
            resolved_at=timezone.now(),
            resolution=AcsUnrecognisedVoucherResolution.DELETED,
        )

        shipment = self._refused_late_answer(acs, monkeypatch)

        row.refresh_from_db()
        assert row.resolution == AcsUnrecognisedVoucherResolution.DELETED
        assert row.duplicate_of_id == shipment.pk

    def test_a_database_error_while_recording_never_fails_the_mint(
        self, acs, sent, monkeypatch, caplog
    ):
        """Phase 3 has committed by then: the record is best effort, and
        its failure is logged at ERROR with the voucher number."""

        def broken(*args, **kwargs):
            raise DatabaseError("connection lost")

        monkeypatch.setattr(
            AcsUnrecognisedVouchers,
            "_keep_unrecognised_vouchers",
            staticmethod(broken),
        )

        with caplog.at_level("ERROR", logger="shipping_acs.services.minting"):
            shipment = self._refused_late_answer(acs, monkeypatch)

        assert shipment.metadata["orphan_vouchers"] == [support.V1]
        assert any(
            r.levelname == "ERROR"
            and support.V1 in r.getMessage()
            and "could not be recorded" in r.getMessage()
            for r in caplog.records
        )
