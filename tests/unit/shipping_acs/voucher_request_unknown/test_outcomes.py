"""How a voucher request's outcome becomes unknown, and what is known."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from django.utils import timezone

from devtools.anonymise import rules
from devtools.anonymise.redaction import key_kind
from order.models.history import OrderHistory
from shipping_acs import voucher_hold
from shipping_acs.admin.shipment import AcsShipmentAdmin
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsOutcomeUnknownError,
    AcsRetryableError,
    AcsVoucherRequestHeldError,
    AcsVoucherRequestUnknownError,
    AcsVoucherResolutionError,
)
from shipping_acs.models import AcsShipment, AcsVoucherHold
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from shipping_acs.tasks.vouchers import create_acs_voucher_for_order
from tests.unit.shipping_acs.voucher_request_unknown import support

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestTheTracedSequence:
    """POST sent, read timeout, ACS created V1 (issue #622, section 1)."""

    def test_one_create_across_retries_redispatch_and_the_admin_button(
        self, acs, sent
    ):

        shipment = support.new_shipment()
        order_id = shipment.order_id

        first = support.run_task_with_retries(order_id)
        again = support.run_task_with_retries(order_id)

        request = RequestFactory().post("/", {"_form_submitted": "on"})
        request.user = get_user_model()(
            id=1, username="staff", is_superuser=True
        )
        with (
            patch(
                "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
            ) as dispatched,
            patch("django.contrib.messages.error") as refused,
        ):
            AcsShipmentAdmin(AcsShipment, AdminSite()).issue_voucher_now(
                request, shipment.pk
            )

        assert len(acs.creates) == 1
        assert first["status"] == "voucher_request_unknown"
        assert again["status"] == "voucher_request_unknown"
        dispatched.assert_not_called()
        refused.assert_called_once()
        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is not None
        assert shipment.voucher_no is None
        assert "mint_started_at" not in shipment.metadata
        assert "Read timed out" in shipment.metadata["last_error"]["error"]
        assert support.email_types(sent) == ["ops.acs_voucher_request_unknown"]
        assert len(support.notes(order_id)) == 1

    def test_the_task_never_reaches_the_rejection_alert(self, acs, sent):
        shipment = support.new_shipment()

        create_acs_voucher_for_order.run(shipment.order_id)

        assert "ops.shipment_rejected" not in support.email_types(sent)

    @pytest.mark.parametrize(
        "lost",
        [
            pytest.param(support.lost_answer(), id="read-timeout"),
            pytest.param(
                AcsOutcomeUnknownError(
                    alias="ACS_Create_Voucher",
                    error_message="ACS server error 502",
                    http_status=502,
                ),
                id="5xx",
            ),
            pytest.param(
                RuntimeError("body could not be decoded"),
                id="an-error-the-client-does-not-classify",
            ),
        ],
    )
    def test_every_lost_answer_leads_to_the_same_state(self, acs, sent, lost):
        acs.first_error = lost
        shipment = support.new_shipment()

        with pytest.raises(AcsVoucherRequestUnknownError):
            AcsVoucherMinting.create_voucher_for_order(shipment.order)

        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is not None
        assert "mint_started_at" not in shipment.metadata

    def test_a_success_answer_without_a_voucher_or_a_message_is_unknown(
        self, acs, sent
    ):
        acs.first_error = None
        shipment = support.new_shipment()

        with patch.object(
            support.Acs,
            "create_voucher",
            lambda self, params, *, request_id: (
                support.Acs.creates.append(params) or {}
            ),
        ):
            with pytest.raises(AcsVoucherRequestUnknownError):
                AcsVoucherMinting.create_voucher_for_order(shipment.order)

        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is not None


class TestKnownOutcomes:
    def test_a_request_that_never_reached_acs_is_sent_again(self, acs, sent):
        acs.first_error = AcsRetryableError(
            alias="ACS_Create_Voucher",
            error_message="ACS connection error: Failed to establish",
        )
        shipment = support.new_shipment()

        result = support.run_task_with_retries(shipment.order_id)

        assert result["status"] == "ok"
        assert len(acs.creates) == 2
        shipment.refresh_from_db()
        assert shipment.voucher_no == support.V2
        assert shipment.voucher_request_unknown_at is None
        assert sent.call_count == 0

    def test_an_acs_refusal_releases_the_claim_and_alerts_as_before(
        self, acs, sent
    ):
        acs.first_error = AcsAPIError(
            alias="ACS_Create_Voucher",
            error_message="Μη αποδεκτός ταχ. Κωδικός",
            raw={"ACSExecution_HasError": True},
        )
        shipment = support.new_shipment()

        result = create_acs_voucher_for_order.run(shipment.order_id)

        assert result["status"] == "acs_api_error"
        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is None
        assert "mint_started_at" not in shipment.metadata
        # The rejection alert (``shipping.alerts``), not the check alert.
        assert sent.call_count == 0
        assert any(
            "η δημιουργία αποστολής απέτυχε" in h.new_value["note"]
            for h in OrderHistory.objects.filter(
                order_id=shipment.order_id, change_type="NOTE"
            )
        )


class TestACrashBeforeTheSave:
    """A claim older than its TTL with no voucher: the worker died
    between the POST and the save, so ACS may hold a voucher."""

    def test_an_expired_claim_is_never_minted_again(self, acs, sent):
        stale = timezone.now() - timedelta(
            seconds=AcsMintClaims._MINT_CLAIM_TTL_SECONDS + 1
        )
        shipment = support.new_shipment(
            metadata={"mint_started_at": stale.isoformat()}
        )

        result = create_acs_voucher_for_order.run(shipment.order_id)

        assert result["status"] == "voucher_request_unknown"
        assert acs.creates == []
        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is not None
        assert "mint_started_at" not in shipment.metadata
        assert support.email_types(sent) == ["ops.acs_voucher_request_unknown"]

    def test_a_claim_inside_its_ttl_still_waits(self, acs, sent):
        fresh = timezone.now() - timedelta(seconds=5)
        shipment = support.new_shipment(
            metadata={"mint_started_at": fresh.isoformat()}
        )

        with pytest.raises(AcsRetryableError):
            AcsVoucherMinting.create_voucher_for_order(shipment.order)

        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is None
        assert acs.creates == []


class TestTypedNotesReachStagingReplaced:
    """CodeRabbit on #626: a note staff type can name the recipient, so it
    is stored only where the staging anonymiser replaces it whole
    (``Kind.FREE_TEXT``, or a JSON key it reads as a note), never in a
    ``Kind.TEXT`` column, which keeps everything but e-mails, phones and
    the row's own known values."""

    TYPED = "Spoke to Maria Papadopoulou, she has the parcel"

    def test_the_resolution_note_of_a_voucher_matching_no_order(self):

        rule = rules.REGISTRY["shipping_acs.AcsUnrecognisedVoucher"]
        assert isinstance(rule, rules.Scrub)

        assert rule.fields["resolution_note"] is rules.Kind.FREE_TEXT

    @pytest.mark.parametrize("action", ["request_again", "close"])
    def test_a_resolution_note_stays_out_of_the_shipment_history(
        self, acs, sent, action
    ):

        shipment = support.unknown_shipment(acs)
        if action == "close":
            AcsShipment.objects.filter(pk=shipment.pk).update(
                shipment_state=AcsShipmentState.CANCELED
            )
            AcsMintClaims.close_voucher_request(
                shipment, user=None, note=self.TYPED
            )
        else:
            with patch(
                "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
            ):
                AcsMintClaims.request_voucher_again(
                    shipment, user=None, note=self.TYPED, parcel_here=False
                )

        history = rules.REGISTRY["shipping_acs.HistoricalAcsShipment"]
        assert isinstance(history, rules.Scrub)
        assert history.fields["history_change_reason"] is rules.Kind.TEXT
        assert not any(
            self.TYPED in (row.history_change_reason or "")
            for row in shipment.history.all()
        )
        [note] = [
            h.new_value
            for h in OrderHistory.objects.filter(
                order_id=shipment.order_id, change_type="NOTE"
            )
            if self.TYPED in h.new_value.get("note", "")
        ]
        assert key_kind("note") is rules.Kind.FREE_TEXT
        assert set(note) == {"note"}

    def test_a_hand_confirmation_is_kept_only_in_the_order_note(
        self, acs, sent
    ):
        shipment = support.unknown_shipment(acs)
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": "M. P.",
        }

        AcsVoucherRepairs.adopt_voucher(
            shipment, support.V1, user=None, confirmed_by_hand=self.TYPED
        )

        shipment.refresh_from_db()
        assert self.TYPED not in str(shipment.metadata)
        assert not any(
            self.TYPED in (row.history_change_reason or "")
            for row in shipment.history.all()
        )


class TestTwoLostAnswersWithTheHoldInForce:
    """Two requests were in flight when ACS failed, so both are of unknown
    outcome and the voucher hold (#631) the first one began is in force
    while staff resolve them: nothing here ends it by hand."""

    def test_both_are_checked_by_staff_while_everything_else_waits(
        self, acs, sent, monkeypatch
    ):
        first, second = support.new_shipment(), support.new_shipment()

        def lose_both(self, params, *, request_id):
            support.Acs.creates.append(params)
            if len(support.Acs.creates) == 1:
                # The second request is out as well when this one's
                # answer is lost; its own answer is lost first.
                with pytest.raises(AcsVoucherRequestUnknownError):
                    AcsVoucherMinting.create_voucher_for_order(second.order)
            raise support.lost_answer()

        monkeypatch.setattr(support.Acs, "create_voucher", lose_both)
        with pytest.raises(AcsVoucherRequestUnknownError):
            AcsVoucherMinting.create_voucher_for_order(first.order)

        hold = AcsVoucherHold.objects.get()
        assert hold.ended_at is None
        assert hold.trial_allowed_at is None
        # Two lost answers of one failure, not a failed first request.
        assert hold.failed_trials == 0
        for shipment in (first, second):
            shipment.refresh_from_db()
            assert shipment.voucher_request_unknown_at is not None
            assert shipment.voucher_request_held_at is None
            # Each unknown state is its own request's: the claim that
            # request took, kept as its identity.
            assert shipment.metadata["unknown_request"]
            assert "mint_started_at" not in shipment.metadata
        assert (
            support.email_types(sent).count("ops.acs_voucher_request_unknown")
            == 2
        )

        # A third order waits: nothing is sent for it.
        third = support.new_shipment()
        with pytest.raises(AcsVoucherRequestHeldError):
            AcsVoucherMinting.create_voucher_for_order(third.order)
        assert len(acs.creates) == 2

        # Staff resolve both checks with the hold in force. An adopt
        # sends no create; a request-again waits like every request.
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": support.as_acs_prints_it(first.order),
        }
        AcsVoucherRepairs.adopt_voucher(first, support.V1, user=None)
        with patch(
            "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
        ):
            AcsMintClaims.request_voucher_again(
                second,
                user=None,
                note="Checked the ACS portal: none.",
                parcel_here=False,
            )
        held = create_acs_voucher_for_order.run(second.order_id)

        first.refresh_from_db()
        second.refresh_from_db()
        assert first.voucher_no == support.V1
        # Both checks are resolved, so neither state names a request.
        assert "unknown_request" not in first.metadata
        assert held["status"] == "voucher_request_held"
        assert second.voucher_request_unknown_at is None
        assert second.voucher_request_held_at is not None
        # Held: it took no claim, so no unknown state can name it.
        assert "mint_started_at" not in second.metadata
        assert "unknown_request" not in second.metadata
        assert len(acs.creates) == 2
        assert AcsVoucherHold.objects.filter(ended_at__isnull=True).count() == 1


class TestRequestAgain:
    def test_staff_who_found_no_voucher_get_exactly_one_new_request(
        self, acs, sent
    ):
        shipment = support.unknown_shipment(acs)

        with patch(
            "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
        ) as dispatched:
            AcsMintClaims.request_voucher_again(
                shipment,
                user=None,
                note="Checked the ACS portal: none.",
                parcel_here=False,
            )
        # The lost answer began a voucher hold (#631): the new request
        # waits until ACS answers again, and is then the one sent first.
        held = create_acs_voucher_for_order.run(shipment.order_id)
        assert held["status"] == "voucher_request_held"
        assert len(acs.creates) == 1
        assert voucher_hold.allow_trial()
        create_acs_voucher_for_order.run(shipment.order_id)

        dispatched.assert_called_once()
        shipment.refresh_from_db()
        assert len(acs.creates) == 2
        assert shipment.voucher_no == support.V2
        assert shipment.voucher_request_unknown_at is None
        assert any(
            "Checked the ACS portal" in note
            for note in support.notes(shipment.order_id)
        )

    def test_a_shipment_without_an_unknown_request_is_refused(self, acs, sent):
        shipment = support.new_shipment()

        with pytest.raises(AcsVoucherResolutionError):
            AcsMintClaims.request_voucher_again(
                shipment, user=None, note="x", parcel_here=False
            )
