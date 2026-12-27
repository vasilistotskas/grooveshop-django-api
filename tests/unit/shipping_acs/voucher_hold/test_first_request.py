"""The request sent first settles its turn, rotates, and owns its claim."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from django.utils import timezone

from order.enum.status import PaymentStatus
from order.models.order import Order
from pay_way.factories import PayWayFactory
from shipping_acs import attention, voucher_hold
from shipping_acs import client as acs_client
from shipping_acs.exceptions import AcsRetryableError
from shipping_acs.models import AcsShipment, AcsVoucherHold
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.tasks.vouchers import (
    create_acs_voucher_for_order,
    issue_held_acs_vouchers,
)
from tests.unit.shipping_acs.voucher_hold import support

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestOnlyTheRequestSentFirstSettlesItsTurn:
    """The turn belongs to the request that took it. Any other request
    of the store can still be out (it left before the hold began, or its
    turn ended with its lease): its outcome is its own order's, and says
    nothing the hold acts on, except that a lost answer is recorded as
    the last failure."""

    @staticmethod
    def _answered_while_another_request_has_the_turn(acs, outcome):
        """Request A leaves while no hold exists. While it is out, B's
        answer is lost (the hold begins), staff say ACS answers again and
        request C takes the turn. Then A is answered with ``outcome``."""
        shipment = support.new_shipment()

        def answered_late():
            support.lose_one_answer(acs)
            assert voucher_hold.allow_trial()
            voucher_hold.admit(lease_seconds=78, request_id=support.OTHER)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        acs.create.append(answered_late)
        result = create_acs_voucher_for_order.run(shipment.order_id)
        shipment.refresh_from_db()
        return shipment, result

    @staticmethod
    def _the_turn_is_still_taken():
        hold = support.open_hold()
        assert hold.trial_allowed_at is not None
        assert hold.trial_until is not None
        assert hold.trial_until > timezone.now()
        assert hold.failed_trials == 0
        return hold

    def test_another_requests_refusal_does_not_free_the_turn(self, acs, sent):
        _shipment_a, result = self._answered_while_another_request_has_the_turn(
            acs,
            support.answer({"Voucher_No": None, "Error_Message": "Λάθος ΤΚ"}),
        )

        assert result["status"] == "acs_api_error"
        self._the_turn_is_still_taken()
        # So no second request goes out beside the one that has the turn.
        next_one = support.new_shipment()
        assert (
            create_acs_voucher_for_order.run(next_one.order_id)["status"]
            == "voucher_request_held"
        )
        assert str(next_one.order_id) not in acs.orders_requested()

    def test_another_requests_lost_answer_is_not_a_failed_first_request(
        self, acs, sent
    ):
        shipment, result = self._answered_while_another_request_has_the_turn(
            acs, support.read_timeout()
        )

        # That order is one of unknown outcome, as always.
        assert result["status"] == "voucher_request_unknown"
        assert shipment.voucher_request_unknown_at is not None
        # The hold records the failure and keeps the turn where it is:
        # the wait is not doubled for a request that was not the first.
        hold = self._the_turn_is_still_taken()
        assert "timeout" in hold.reason

        # So the voucher of the request that has the turn ends the hold.
        voucher_hold.record_voucher(support.OTHER)

        assert not AcsVoucherHold.objects.filter(ended_at__isnull=True).exists()

    def test_another_requests_http_error_does_not_close_the_hold_again(
        self, acs, sent
    ):
        _shipment_a, result = self._answered_while_another_request_has_the_turn(
            acs, support.response(429, text="<html>proxy</html>")
        )

        assert result["status"] == "acs_api_error"
        hold = self._the_turn_is_still_taken()
        assert "429" not in hold.reason

    def test_another_requests_voucher_does_not_end_the_hold(self, acs, sent):
        """It left before the lost answer that began the hold, so it shows
        nothing newer: the same reason a voucher changes nothing while
        the hold is closed. The request sent to find out is still out."""
        shipment, result = self._answered_while_another_request_has_the_turn(
            acs, support.answer({"Voucher_No": "7401579996"})
        )

        assert result["status"] == "ok"
        assert shipment.voucher_no == "7401579996"
        self._the_turn_is_still_taken()

    def test_a_request_whose_turn_was_taken_over_no_longer_settles_it(
        self, acs, sent
    ):
        """Its lease ended (a worker stopped, or a request slower than
        any timeout bounds) and the next request took the turn: what the
        old one reports afterwards is no longer the first request's."""
        support.lose_one_answer(acs)
        support.wait_is_over()
        assert voucher_hold.allow_trial()
        voucher_hold.admit(lease_seconds=78, request_id=support.OTHER)
        AcsVoucherHold.objects.update(
            trial_until=timezone.now() - timedelta(seconds=1)
        )
        taker = support.new_shipment()

        def the_old_request_reports_late():
            voucher_hold.record_no_answer("ACS HTTP 429", support.OTHER)
            voucher_hold.record_refusal(support.OTHER)
            return support.answer({"Voucher_No": "7401579995"})

        acs.create.append(the_old_request_reports_late)

        result = create_acs_voucher_for_order.run(taker.order_id)

        assert result["status"] == "ok"
        hold = AcsVoucherHold.objects.get()
        assert hold.ended_at is not None
        assert hold.failed_trials == 0

    def test_a_lost_answer_of_the_request_that_has_the_turn_doubles_the_wait(
        self, acs, sent
    ):
        support.lose_one_answer(acs)
        support.wait_is_over()
        assert voucher_hold.allow_trial()
        voucher_hold.admit(lease_seconds=78, request_id=support.OTHER)

        voucher_hold.record_unknown_outcome(
            "ACS server error 504", support.OTHER
        )

        hold = support.open_hold()
        assert hold.failed_trials == 1
        assert hold.trial_allowed_at is None
        assert hold.trial_until is None


class TestTheFirstRequestRotates:
    """Which held order is sent first must not depend on one order: an
    order whose request cannot be sent would otherwise be chosen on
    every tick while the rest wait behind it."""

    @staticmethod
    def _two_held_orders(acs):
        support.lose_one_answer(acs)
        first, second = support.new_shipment(), support.new_shipment()
        for shipment in (first, second):
            create_acs_voucher_for_order.run(shipment.order_id)
        support.wait_is_over()
        return first, second

    def test_the_order_tried_longest_ago_goes_first(self, acs, sent):
        """Whatever became of the request the sweep sent, even one that
        never ran: the choice is the sweep's own record."""
        first, second = self._two_held_orders(acs)
        assert voucher_hold.allow_trial()

        with patch.object(
            create_acs_voucher_for_order, "apply_async"
        ) as dispatched:
            for _tick in range(3):
                issue_held_acs_vouchers.run()

        assert [call.kwargs["args"] for call in dispatched.call_args_list] == [
            [first.order_id],
            [second.order_id],
            [first.order_id],
        ]

    def test_an_order_whose_request_never_connects_goes_to_the_back(
        self, acs, sent
    ):
        first, second = self._two_held_orders(acs)
        acs.create.append(requests.ConnectTimeout("connect timed out"))

        def once(*, args, countdown):
            # Without Celery's own retries of the request.
            try:
                create_acs_voucher_for_order.run(*args)
            except AcsRetryableError:
                pass

        with patch.object(
            create_acs_voucher_for_order, "apply_async", side_effect=once
        ):
            issue_held_acs_vouchers.run()
            issue_held_acs_vouchers.run()

        assert acs.orders_requested()[-2:] == [
            str(first.order_id),
            str(second.order_id),
        ]
        second.refresh_from_db()
        assert second.voucher_no
        first.refresh_from_db()
        assert first.voucher_request_held_at is not None

    def test_an_order_that_awaits_payment_again_no_longer_waits_for_acs(
        self, acs, sent
    ):
        """The mint refuses an order the shopper owes online, before any
        claim. It waits for the payment now, whose webhook dispatches the
        mint again; left stamped, the sweep would choose it for nothing."""
        first, second = self._two_held_orders(acs)
        Order.objects.filter(pk=first.order_id).update(
            pay_way=PayWayFactory.create_online_payment(),
            payment_status=PaymentStatus.PENDING,
        )

        result = create_acs_voucher_for_order.run(first.order_id)

        assert result["status"] == "awaiting_payment"
        first.refresh_from_db()
        assert first.voucher_request_held_at is None
        assert set(
            attention.voucher_requests_held().values_list("pk", flat=True)
        ) == {second.pk}
        assert str(first.order_id) not in acs.orders_requested()

        issue_held_acs_vouchers.run()

        assert acs.orders_requested()[-1] == str(second.order_id)


class TestARequestOwnsItsClaim:
    """The hold beside the rule that an unknown state belongs to one
    request (#647): the request sent first is a mint like any other, with
    its own claim; a held request has none, so it can own nothing."""

    @staticmethod
    def _one_request_first(acs):
        support.lose_one_answer(acs)
        probe = support.new_shipment()
        create_acs_voucher_for_order.run(probe.order_id)
        support.wait_is_over()
        assert voucher_hold.allow_trial()
        return probe

    def test_the_request_sent_first_owns_its_unknown_outcome(self, acs, sent):
        probe = self._one_request_first(acs)
        seen = {}

        def lose_it():
            seen["claim"] = AcsShipment.objects.get(pk=probe.pk).metadata[
                "mint_started_at"
            ]
            raise support.read_timeout()

        acs.create.append(lose_it)

        result = create_acs_voucher_for_order.run(probe.order_id)

        assert result["status"] == "voucher_request_unknown"
        probe.refresh_from_db()
        assert probe.voucher_request_unknown_at is not None
        assert probe.metadata["unknown_request"] == seen["claim"]
        assert "mint_started_at" not in probe.metadata
        assert probe.voucher_request_held_at is None
        assert support.open_hold().failed_trials == 1

    def test_its_own_late_answer_is_saved_and_ends_the_hold(self, acs, sent):
        probe = self._one_request_first(acs)
        seen = {}

        def answer_late():
            # Its claim outlived the TTL and another worker recorded the
            # outcome as unknown, as the next mint or a pickup-list run
            # does with an expired claim. Then the answer arrives.
            fresh = AcsShipment.objects.get(pk=probe.pk)
            seen["claim"] = fresh.metadata["mint_started_at"]
            AcsMintClaims._set_voucher_request_unknown(fresh)
            seen["unknown_request"] = fresh.metadata["unknown_request"]
            return support.answer({"Voucher_No": "7401579998"})

        acs.create.append(answer_late)

        result = create_acs_voucher_for_order.run(probe.order_id)

        assert result["status"] == "ok"
        assert seen["unknown_request"] == seen["claim"]
        probe.refresh_from_db()
        assert probe.voucher_no == "7401579998"
        assert probe.voucher_request_unknown_at is None
        assert "unknown_request" not in probe.metadata
        assert probe.voucher_request_held_at is None
        assert not AcsVoucherHold.objects.filter(ended_at__isnull=True).exists()

    def test_a_held_request_takes_no_claim_and_releases_none(self, acs, sent):
        support.lose_one_answer(acs)
        waiting = support.new_shipment()

        with (
            patch.object(AcsMintClaims, "_release_mint_claim") as released,
            patch.object(AcsMintClaims, "_voucher_request_lost") as lost,
        ):
            result = create_acs_voucher_for_order.run(waiting.order_id)

        assert result["status"] == "voucher_request_held"
        released.assert_not_called()
        lost.assert_not_called()
        waiting.refresh_from_db()
        assert "mint_started_at" not in (waiting.metadata or {})
        assert "unknown_request" not in (waiting.metadata or {})

    def test_a_request_stopped_at_its_slot_releases_its_own_claim_only(
        self, acs, sent, monkeypatch
    ):
        real_slot = acs_client.acs_request_slot
        real_release = AcsMintClaims._release_mint_claim
        releases = []

        @contextmanager
        def slot_freed_by_the_failed_request(**kwargs):
            voucher_hold.record_unknown_outcome(
                "ACS server error 502", support.OTHER
            )
            with real_slot(**kwargs):
                yield

        def release(shipment, claim, **kwargs):
            on_the_row = AcsShipment.objects.get(pk=shipment.pk).metadata.get(
                "mint_started_at"
            )
            releases.append((on_the_row, claim, kwargs))
            return real_release(shipment, claim, **kwargs)

        monkeypatch.setattr(
            acs_client, "acs_request_slot", slot_freed_by_the_failed_request
        )
        monkeypatch.setattr(AcsMintClaims, "_release_mint_claim", release)
        waiting = support.new_shipment()

        with patch.object(AcsMintClaims, "_voucher_request_lost") as lost:
            result = create_acs_voucher_for_order.run(waiting.order_id)

        assert result["status"] == "voucher_request_held"
        lost.assert_not_called()
        [(on_the_row, claim, kwargs)] = releases
        assert claim is not None
        assert claim == on_the_row
        assert kwargs == {"held": True}
        waiting.refresh_from_db()
        assert "mint_started_at" not in waiting.metadata
        assert "unknown_request" not in waiting.metadata

    @staticmethod
    def _later_request_is_held_while_the_first_is_out(acs, answer):
        """Request A is out. Its claim expires and is recorded as unknown;
        staff find no voucher at ACS and request again; that request is
        held, because ACS is failing. Then A is answered with ``answer``."""
        shipment = support.new_shipment()
        later = {}

        def answered_late():
            fresh = AcsShipment.objects.get(pk=shipment.pk)
            AcsMintClaims._set_voucher_request_unknown(fresh)
            voucher_hold.record_unknown_outcome(
                "ACS server error 502", support.OTHER
            )
            with patch(
                "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
            ):
                AcsMintClaims.request_voucher_again(
                    fresh,
                    user=None,
                    note="Checked the ACS portal: none.",
                    parcel_here=False,
                )
            later["result"] = create_acs_voucher_for_order.run(
                shipment.order_id
            )
            return answer

        acs.create.append(answered_late)
        result = create_acs_voucher_for_order.run(shipment.order_id)
        assert later["result"]["status"] == "voucher_request_held"
        shipment.refresh_from_db()
        return shipment, result

    def test_a_stale_voucher_is_deleted_and_the_later_held_request_still_waits(
        self, acs, sent
    ):
        """Phase 3 clears the held stamp only with the voucher it saves.
        A stale answer is deleted at ACS and saves nothing, and the stamp
        on the row is the later request's: the sweep must still send it."""
        shipment, _result = self._later_request_is_held_while_the_first_is_out(
            acs, support.answer({"Voucher_No": "7401579997"})
        )

        assert acs.aliases() == [support.CREATE, support.DELETE]
        assert shipment.voucher_no is None
        assert shipment.voucher_request_unknown_at is None
        assert shipment.voucher_request_held_at is not None
        assert set(
            attention.voucher_requests_held().values_list("pk", flat=True)
        ) == {shipment.pk}

        support.wait_is_over()
        issue_held_acs_vouchers.run()

        shipment.refresh_from_db()
        assert shipment.voucher_no
        assert shipment.voucher_no != "7401579997"
        assert shipment.voucher_request_held_at is None

    def test_a_stale_refusal_leaves_the_later_held_request_waiting(
        self, acs, sent
    ):
        shipment, result = self._later_request_is_held_while_the_first_is_out(
            acs,
            support.answer({"Voucher_No": None, "Error_Message": "Λάθος ΤΚ"}),
        )

        assert result["status"] == "acs_api_error"
        assert shipment.voucher_request_held_at is not None
        assert set(
            attention.voucher_requests_held().values_list("pk", flat=True)
        ) == {shipment.pk}
