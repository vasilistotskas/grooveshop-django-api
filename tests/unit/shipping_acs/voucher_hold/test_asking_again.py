"""Asking ACS again once a hold's wait is over."""

from __future__ import annotations

from datetime import timedelta

import pytest
import requests
from django.utils import timezone

from shipping_acs import attention, voucher_hold
from shipping_acs.client import worst_case_request_seconds
from shipping_acs.exceptions import AcsRetryableError
from shipping_acs.models import AcsVoucherHold
from shipping_acs.tasks.vouchers import (
    create_acs_voucher_for_order,
    issue_held_acs_vouchers,
)
from tests.unit.shipping_acs.voucher_hold import support

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestAskingAcsAgain:
    def test_nothing_is_asked_before_the_wait_is_over(self, acs, sent):
        support.lose_one_answer(acs)
        _shipment_held = support.new_shipment()
        create_acs_voucher_for_order.run(_shipment_held.order_id)

        result = issue_held_acs_vouchers.run()

        assert result == {"status": "held", "dispatched": 0}
        assert acs.aliases() == [support.CREATE]

    def test_a_read_acs_answers_lets_one_request_go_first(self, acs, sent):
        support.lose_one_answer(acs)
        first, second = support.new_shipment(), support.new_shipment()
        for shipment in (first, second):
            create_acs_voucher_for_order.run(shipment.order_id)
        support.wait_is_over()

        result = issue_held_acs_vouchers.run()

        # One read, then ONE voucher request: the oldest held order.
        assert result == {"status": "one_request_first", "dispatched": 1}
        assert acs.aliases() == [support.CREATE, support.PROBE, support.CREATE]
        assert acs.orders_requested()[-1] == str(first.order_id)
        first.refresh_from_db()
        second.refresh_from_db()
        assert first.voucher_no and first.voucher_request_held_at is None
        assert second.voucher_no is None
        assert second.voucher_request_held_at is not None
        # ACS answered it, so the hold is over and the rest follow.
        assert not AcsVoucherHold.objects.filter(ended_at__isnull=True).exists()

        result = issue_held_acs_vouchers.run()

        assert result == {"status": "open", "dispatched": 1}
        second.refresh_from_db()
        assert second.voucher_no and second.voucher_request_held_at is None
        assert acs.aliases() == [
            support.CREATE,
            support.PROBE,
            support.CREATE,
            support.CREATE,
        ]

    def test_a_read_that_fails_keeps_everything_held(self, acs, sent):
        support.lose_one_answer(acs)
        waiting = support.new_shipment()
        create_acs_voucher_for_order.run(waiting.order_id)
        support.wait_is_over()
        acs.probe = support.response(503, text="Service Unavailable")

        result = issue_held_acs_vouchers.run()

        assert result == {"status": "held", "dispatched": 0}
        assert acs.aliases() == [support.CREATE, support.PROBE]
        hold = support.open_hold()
        assert hold.trial_allowed_at is None
        assert hold.failed_trials == 0

    def test_a_first_request_that_fails_closes_the_hold_again(self, acs, sent):
        support.lose_one_answer(acs)
        first, second = support.new_shipment(), support.new_shipment()
        for shipment in (first, second):
            create_acs_voucher_for_order.run(shipment.order_id)
        support.wait_is_over()
        sent.reset_mock()
        acs.create.append(support.read_timeout())
        before = timezone.now()

        result = issue_held_acs_vouchers.run()

        assert result == {"status": "one_request_first", "dispatched": 1}
        hold = support.open_hold()
        assert hold.trial_allowed_at is None
        assert hold.failed_trials == 1
        assert hold.last_failure_at >= before
        # Twice the first wait.
        assert hold.retry_after - hold.last_failure_at == timedelta(seconds=600)
        # Only that one order is left to check at ACS; the other one was
        # never sent and still waits.
        first.refresh_from_db()
        second.refresh_from_db()
        assert first.voucher_request_unknown_at is not None
        assert second.voucher_request_unknown_at is None
        assert second.voucher_request_held_at is not None
        assert acs.orders_requested().count(str(second.order_id)) == 0
        assert [call.args[0] for call in sent.call_args_list] == [
            "ops.acs_voucher_request_unknown"
        ]

        # And the sweep sends nothing until the doubled wait is over.
        assert issue_held_acs_vouchers.run() == {
            "status": "held",
            "dispatched": 0,
        }

    def test_the_wait_doubles_up_to_its_cap(self, settings):
        settings.ACS_VOUCHER_HOLD_RETRY_SECONDS = 300
        settings.ACS_VOUCHER_HOLD_RETRY_MAX_SECONDS = 3600
        now = timezone.now()
        waits = [
            AcsVoucherHold(
                started_at=now, last_failure_at=now, failed_trials=failed
            ).retry_after
            - now
            for failed in (0, 1, 2, 3, 4, 40)
        ]

        assert [wait.total_seconds() for wait in waits] == [
            300,
            600,
            1200,
            2400,
            3600,
            3600,
        ]

    def test_a_second_request_waits_while_the_first_is_in_flight(
        self, acs, sent
    ):
        """One request first, across workers: whoever takes the hold's
        row first is the one request, and a request arriving while it is
        in flight is held."""
        support.lose_one_answer(acs)
        first, second = support.new_shipment(), support.new_shipment()
        support.wait_is_over()
        assert voucher_hold.allow_trial()
        concurrent: dict = {}

        def while_the_first_is_in_flight():
            concurrent["result"] = create_acs_voucher_for_order.run(
                second.order_id
            )
            concurrent["posts"] = len(acs.posts)
            return support.answer({"Voucher_No": "7401579999"})

        acs.create.append(while_the_first_is_in_flight)

        result = create_acs_voucher_for_order.run(first.order_id)

        assert result["status"] == "ok"
        assert concurrent["result"]["status"] == "voucher_request_held"
        # Lost answer, then the one first request; the second was not sent.
        assert concurrent["posts"] == 2
        assert acs.orders_requested()[1:] == [str(first.order_id)]
        second.refresh_from_db()
        assert second.voucher_request_held_at is not None
        assert second.voucher_request_unknown_at is None

    def test_a_first_request_whose_worker_died_does_not_block_the_next(
        self, acs, sent
    ):
        support.lose_one_answer(acs)
        support.wait_is_over()
        assert voucher_hold.allow_trial()
        voucher_hold.admit(lease_seconds=78, request_id=support.OTHER)
        blocked = support.new_shipment()
        assert (
            create_acs_voucher_for_order.run(blocked.order_id)["status"]
            == "voucher_request_held"
        )

        AcsVoucherHold.objects.update(
            trial_until=timezone.now() - timedelta(seconds=1)
        )
        result = create_acs_voucher_for_order.run(blocked.order_id)

        assert result["status"] == "ok"
        assert not AcsVoucherHold.objects.filter(ended_at__isnull=True).exists()

    def test_an_answer_while_closed_does_not_end_the_hold(self, acs, sent):
        """A request already in flight when the hold began: its answer
        came from before ACS was asked again, so the wait stands."""
        support.lose_one_answer(acs)

        voucher_hold.record_voucher(support.OTHER)

        assert support.open_hold().trial_allowed_at is None

    @pytest.mark.parametrize(
        "not_sent",
        [
            lambda: requests.ConnectTimeout("connect timed out"),
            lambda: support.response(403, text="Forbidden"),
            lambda: support.response(406, text="Not Acceptable"),
        ],
        ids=["never-connected", "403", "406"],
    )
    def test_a_first_request_that_was_not_sent_frees_its_turn_at_once(
        self, acs, sent, not_sent
    ):
        """A connection never made, or the 403/406 the manual describes
        as rejections: ACS processed nothing, and that is known now. The
        hold stays "one request first" and the next request goes at
        once, not after the lease of the one that went nowhere."""
        support.lose_one_answer(acs)
        first, second = support.new_shipment(), support.new_shipment()
        support.wait_is_over()
        assert voucher_hold.allow_trial()
        acs.create.append(not_sent())

        with pytest.raises(AcsRetryableError):
            create_acs_voucher_for_order.run(first.order_id)

        hold = support.open_hold()
        assert hold.trial_allowed_at is not None
        assert hold.failed_trials == 0
        assert hold.trial_until is None

        result = create_acs_voucher_for_order.run(second.order_id)

        assert result["status"] == "ok"
        assert not AcsVoucherHold.objects.filter(ended_at__isnull=True).exists()

    def test_a_turn_left_by_a_dead_worker_is_over_before_the_next_tick(
        self, settings
    ):
        """The lease is the longest one request can last
        (``worst_case_request_seconds``, 78 s at the defaults) and the
        sweep runs every 5 minutes, so a turn nobody gave back costs at
        most the tick it was taken in."""
        schedule = settings.CELERY_BEAT_SCHEDULE["issue-held-acs-vouchers"][
            "schedule"
        ]
        minutes = sorted(schedule.minute)
        tick_seconds = (minutes[1] - minutes[0]) * 60

        assert (
            worst_case_request_seconds(settings.ACS_HTTP_TIMEOUT) < tick_seconds
        )

    def test_a_request_let_through_that_never_connects_stays_held(
        self, acs, sent
    ):
        """Let through as the one request first, and the connection is
        never made, on every attempt the task has. Nothing reached ACS,
        so the order still waits and the sweep is still its retry."""
        support.lose_one_answer(acs)
        waiting = support.new_shipment()
        create_acs_voucher_for_order.run(waiting.order_id)
        waiting.refresh_from_db()
        held_since = waiting.voucher_request_held_at
        support.wait_is_over()
        assert voucher_hold.allow_trial()

        for _attempt in range(create_acs_voucher_for_order.max_retries + 1):
            # Each attempt gives its turn back, so the retry can take it.
            acs.create.append(requests.ConnectTimeout("connect timed out"))
            with pytest.raises(AcsRetryableError):
                create_acs_voucher_for_order.run(waiting.order_id)

        waiting.refresh_from_db()
        assert waiting.voucher_request_held_at == held_since
        assert waiting.voucher_request_unknown_at is None
        assert "mint_started_at" not in waiting.metadata
        assert set(
            attention.voucher_requests_held().values_list("pk", flat=True)
        ) == {waiting.pk}

        issue_held_acs_vouchers.run()

        waiting.refresh_from_db()
        assert waiting.voucher_no
        assert waiting.voucher_request_held_at is None
        assert not AcsVoucherHold.objects.filter(ended_at__isnull=True).exists()
