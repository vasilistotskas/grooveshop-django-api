"""A lost answer begins a hold, and nothing is sent while it lasts."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from django.utils import timezone

from shipping_acs import attention, voucher_hold
from shipping_acs import client as acs_client
from shipping_acs.admin.shipment import AcsShipmentAdmin
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsRetryableError,
    AcsVoucherRequestHeldError,
    AcsVoucherRequestUnknownError,
)
from shipping_acs.models import AcsApiCall, AcsShipment, AcsVoucherHold
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.tasks.vouchers import create_acs_voucher_for_order
from tenant import celery as tenant_celery
from tests.unit.shipping_acs.voucher_hold import support

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestALostAnswerBeginsAHold:
    @pytest.mark.parametrize(
        "lost",
        [
            lambda: support.response(502, text="Bad Gateway"),
            lambda: support.response(503, text="Service Unavailable"),
            support.read_timeout,
            lambda: requests.ConnectionError("Connection aborted."),
            lambda: support.response(200, text="<html>maintenance</html>"),
            # A success with neither a voucher number nor a refusal.
            lambda: support.answer({"Voucher_No": None, "Error_Message": None}),
        ],
        ids=["502", "503", "read-timeout", "dropped", "not-json", "no-number"],
    )
    def test_every_unknown_outcome_of_a_create_begins_it(self, acs, sent, lost):
        shipment = support.lose_one_answer(acs, lost())

        hold = support.open_hold()
        assert hold.trial_allowed_at is None
        assert hold.failed_trials == 0
        assert hold.reason
        # #626 holds: that order is one of unknown outcome, alerted once.
        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is not None
        assert shipment.voucher_request_held_at is None
        assert [call.args[0] for call in sent.call_args_list] == [
            "ops.acs_voucher_request_unknown"
        ]

    def test_a_request_that_never_reached_acs_begins_none(self, acs, sent):
        acs.create.append(requests.ConnectTimeout("connect timed out"))
        shipment = support.new_shipment()

        with pytest.raises(AcsRetryableError):
            create_acs_voucher_for_order.run(shipment.order_id)

        assert not AcsVoucherHold.objects.exists()

    def test_a_refusal_by_acs_begins_none(self, acs, sent):
        acs.create.append(
            support.answer({"Voucher_No": None, "Error_Message": "Λάθος ΤΚ"})
        )
        shipment = support.new_shipment()

        result = create_acs_voucher_for_order.run(shipment.order_id)

        assert result["status"] == "acs_api_error"
        assert not AcsVoucherHold.objects.exists()

    def test_an_expired_claim_begins_none(self, acs, sent):
        """A worker that stopped mid-request says nothing about ACS now."""
        shipment = support.new_shipment(
            metadata={
                "mint_started_at": (
                    timezone.now() - timedelta(seconds=400)
                ).isoformat()
            }
        )

        result = create_acs_voucher_for_order.run(shipment.order_id)

        assert result["status"] == "voucher_request_unknown"
        assert not AcsVoucherHold.objects.exists()

    def test_a_second_lost_answer_keeps_the_one_hold(self, acs, sent):
        support.lose_one_answer(acs)
        first = support.open_hold()

        voucher_hold.record_unknown_outcome(
            "ACS server error 504", support.OTHER
        )

        hold = support.open_hold()
        assert hold.pk == first.pk
        assert hold.started_at == first.started_at
        assert hold.reason == "ACS server error 504"
        # Not a failed first request: none was allowed yet.
        assert hold.failed_trials == 0


class TestWhileHeldNothingIsSent:
    def test_the_next_order_is_not_sent_and_stays_retryable(self, acs, sent):
        support.lose_one_answer(acs)
        sent.reset_mock()
        waiting = support.new_shipment()

        result = create_acs_voucher_for_order.run(waiting.order_id)

        assert result["status"] == "voucher_request_held"
        assert acs.aliases() == [support.CREATE]  # only the one that was lost
        waiting.refresh_from_db()
        assert waiting.voucher_request_held_at is not None
        assert waiting.voucher_request_unknown_at is None
        assert waiting.voucher_no is None
        assert waiting.shipment_state == AcsShipmentState.PENDING_CREATION
        # No claim to expire into the unknown state, no request an
        # unknown state could belong to, no error recorded.
        assert "mint_started_at" not in (waiting.metadata or {})
        assert "unknown_request" not in (waiting.metadata or {})
        assert "last_error" not in (waiting.metadata or {})
        # Nothing was sent, so it is not a request in flight for the
        # pickup-list run, a delete at ACS or a reset for a re-mint.
        assert not AcsMintClaims._mint_in_flight()
        # No per-order alert for a held order.
        sent.assert_not_called()
        # The call history holds the one create that was sent and lost.
        assert AcsApiCall.objects.filter(alias=support.CREATE).count() == 1

    def test_the_service_says_it_was_held_as_a_retryable_known_outcome(
        self, acs, sent
    ):
        support.lose_one_answer(acs)
        waiting = support.new_shipment()

        with pytest.raises(AcsVoucherRequestHeldError) as held:
            AcsVoucherMinting.create_voucher_for_order(waiting.order)

        assert isinstance(held.value, AcsRetryableError)
        assert AcsMintClaims._outcome_is_known(held.value)

    def test_a_request_waiting_for_a_slot_when_the_hold_begins_is_not_sent(
        self, acs, sent, monkeypatch
    ):
        """It passed the first check while ACS still looked fine, then
        waited for a request slot behind the request that failed. The
        slot is where "send or not" is decided, so the blast radius is
        the requests already in flight, not the queue behind them."""
        real_slot = acs_client.acs_request_slot

        @contextmanager
        def slot_freed_by_the_failed_request(**kwargs):
            voucher_hold.record_unknown_outcome(
                "ACS server error 502", support.OTHER
            )
            with real_slot(**kwargs):
                yield

        monkeypatch.setattr(
            acs_client, "acs_request_slot", slot_freed_by_the_failed_request
        )
        waiting = support.new_shipment()

        result = create_acs_voucher_for_order.run(waiting.order_id)

        assert result["status"] == "voucher_request_held"
        assert acs.posts == []
        waiting.refresh_from_db()
        assert waiting.voucher_request_held_at is not None
        assert waiting.voucher_request_unknown_at is None
        # The claim it took is released, or it would expire into the
        # unknown state for a request that was never sent.
        assert "mint_started_at" not in waiting.metadata
        assert not AcsMintClaims._mint_in_flight()
        assert "last_error" not in waiting.metadata
        sent.assert_not_called()
        # Not a call to ACS, so the call history shows no failed create.
        assert not AcsApiCall.objects.filter(alias=support.CREATE).exists()

    def test_a_hold_that_cannot_be_read_sends_nothing_and_is_retried(
        self, acs, sent
    ):
        waiting = support.new_shipment()

        with (
            patch(
                "shipping_acs.voucher_hold.admit",
                side_effect=RuntimeError("no database"),
            ) as asked,
            pytest.raises(AcsRetryableError),
        ):
            AcsVoucherMinting.create_voucher_for_order(waiting.order)

        asked.assert_called_once()
        assert acs.posts == []
        assert not AcsApiCall.objects.filter(alias=support.CREATE).exists()
        waiting.refresh_from_db()
        assert waiting.voucher_request_unknown_at is None
        assert "mint_started_at" not in waiting.metadata

    def test_other_acs_calls_are_not_held(self, acs, sent):
        support.lose_one_answer(acs)

        acs_client.AcsClient().get_pickup_lists(pickup_date="2026-11-10")

        assert acs.aliases() == [support.CREATE, support.PROBE]

    def test_an_unknown_outcome_still_wins_over_the_hold(self, acs, sent):
        """A shipment already of unknown outcome is refused as such: the
        hold must never turn it back into something the sweep sends."""
        unknown = support.lose_one_answer(acs)

        with pytest.raises(AcsVoucherRequestUnknownError):
            AcsVoucherMinting.create_voucher_for_order(unknown.order)

        unknown.refresh_from_db()
        assert unknown.voucher_request_held_at is None
        assert unknown.pk not in set(
            attention.voucher_requests_held().values_list("pk", flat=True)
        )

    def test_issue_voucher_now_says_the_request_waits(self, acs, sent):
        support.lose_one_answer(acs)
        waiting = support.new_shipment()
        admin = AcsShipmentAdmin(AcsShipment, AdminSite())
        request = RequestFactory().post("/", {"_form_submitted": "on"})
        request.user = get_user_model()(
            id=1, username="staff", is_superuser=True
        )

        with (
            patch("django.contrib.messages.warning") as warned,
            patch("django.contrib.messages.info") as informed,
        ):
            response = admin.issue_voucher_now(request, waiting.pk)

        assert response["HX-Redirect"].endswith("/shipping_acs/acsshipment/")
        assert "held" in str(warned.call_args.args[1])
        informed.assert_not_called()
        waiting.refresh_from_db()
        assert waiting.voucher_request_held_at is not None
        assert acs.aliases() == [support.CREATE]

    @pytest.mark.parametrize(
        ("state", "told_it_waits"),
        [
            ("no hold", False),
            ("closed", True),
            ("one request first, the turn free", False),
            ("one request first, the turn taken", True),
        ],
    )
    def test_issue_voucher_now_says_what_the_mint_will_do(
        self, acs, sent, state, told_it_waits
    ):
        """The message follows the rule the mint follows
        (``voucher_hold.holding``), as it stands at the press. A hold
        that lets one request go and has the turn free does not hold
        this request: it is the one sent, so staff are not told it
        waits."""
        if state != "no hold":
            support.lose_one_answer(acs)
        if state.startswith("one request first"):
            assert voucher_hold.allow_trial()
        if state.endswith("the turn taken"):
            voucher_hold.admit(lease_seconds=78, request_id=support.OTHER)
        shipment = support.new_shipment()
        admin = AcsShipmentAdmin(AcsShipment, AdminSite())
        request = RequestFactory().post("/", {"_form_submitted": "on"})
        request.user = get_user_model()(
            id=1, username="staff", is_superuser=True
        )

        # As in production, the worker runs the task after the page has
        # answered (here the dispatch would run it inline, before the
        # message is chosen).
        with (
            patch("django.contrib.messages.warning") as warned,
            patch("django.contrib.messages.info") as informed,
            patch.object(tenant_celery, "dispatch_on_commit") as dispatched,
        ):
            admin.issue_voucher_now(request, shipment.pk)
        dispatched.assert_called_once_with(
            create_acs_voucher_for_order, [shipment.order_id]
        )
        create_acs_voucher_for_order.run(shipment.order_id)

        shipment.refresh_from_db()
        if told_it_waits:
            assert "held" in str(warned.call_args.args[1])
            informed.assert_not_called()
            assert shipment.voucher_request_held_at is not None
            assert shipment.voucher_no is None
        else:
            warned.assert_not_called()
            assert "dispatched" in str(informed.call_args.args[1])
            assert shipment.voucher_no
            assert shipment.voucher_request_held_at is None
