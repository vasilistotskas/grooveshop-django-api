"""What ends a hold: ACS answering, the retry budget, staff."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib import messages
from django.contrib.admin.models import LogEntry
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory
from django.utils import timezone

from order.enum.status import OrderStatus
from shipping_acs import voucher_hold
from shipping_acs.admin.vouchers import AcsVoucherHoldAdmin
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment, AcsVoucherHold
from shipping_acs.tasks.fanout import fanout_issue_held_acs_vouchers
from shipping_acs.tasks.vouchers import (
    create_acs_voucher_for_order,
    issue_held_acs_vouchers,
)
from tenant import celery as tenant_celery
from tests.unit.shipping_acs.voucher_hold import support

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestWhatEndsAHold:
    """Only a voucher shows that creating one works again.

    A refusal in ACS's own envelope shows ACS executed a create, not that
    one succeeds: the hold stays "one request first", the refused order
    leaves the queue (it is staff's to fix, as before) and the next held
    order goes next. An HTTP 4xx that is not ACS's envelope (a proxy's
    429, a gateway's 404) shows nothing about ACS: like a first request
    that lost its answer, it closes the hold again and doubles the wait.
    It shows nothing about the order either, so a held order stays held.
    """

    @staticmethod
    def _one_request_first(acs):
        support.lose_one_answer(acs)
        first, second = support.new_shipment(), support.new_shipment()
        for shipment in (first, second):
            create_acs_voucher_for_order.run(shipment.order_id)
        support.wait_is_over()
        return first, second

    @pytest.mark.parametrize(
        "refusal",
        [
            lambda: support.answer(
                {"Voucher_No": None, "Error_Message": "Λάθος ΤΚ"}
            ),
            lambda: support.response(
                200,
                {
                    "ACSExecution_HasError": True,
                    "ACSExecutionErrorMessage": "Error fill data error",
                },
            ),
        ],
        ids=["value-row-message", "execution-error"],
    )
    def test_a_refusal_by_acs_keeps_the_hold_and_the_next_order_goes_next(
        self, acs, sent, refusal
    ):
        refused, next_one = self._one_request_first(acs)
        acs.create.append(refusal())

        result = issue_held_acs_vouchers.run()

        assert result == {"status": "one_request_first", "dispatched": 1}
        hold = support.open_hold()
        assert hold.trial_allowed_at is not None
        assert hold.failed_trials == 0
        # ACS answered, so the turn is free at once, not after its lease.
        assert hold.trial_until is None
        refused.refresh_from_db()
        assert refused.voucher_request_held_at is None
        assert refused.voucher_request_unknown_at is None

        result = issue_held_acs_vouchers.run()

        # The next held order, never the refused one again.
        assert result == {"status": "one_request_first", "dispatched": 1}
        assert acs.orders_requested().count(str(refused.order_id)) == 1
        assert acs.orders_requested()[-1] == str(next_one.order_id)
        next_one.refresh_from_db()
        assert next_one.voucher_no
        assert not AcsVoucherHold.objects.filter(ended_at__isnull=True).exists()

    @pytest.mark.parametrize("status", [400, 401, 404, 429])
    def test_an_http_error_that_is_not_acs_answering_closes_it_again(
        self, acs, sent, status
    ):
        first, second = self._one_request_first(acs)
        first.refresh_from_db()
        held_since = first.voucher_request_held_at
        acs.create.append(support.response(status, text="<html>proxy</html>"))

        with patch(support.ALERT) as alerted:
            result = issue_held_acs_vouchers.run()

        assert result == {"status": "one_request_first", "dispatched": 1}
        hold = support.open_hold()
        assert hold.trial_allowed_at is None
        assert hold.failed_trials == 1
        assert str(status) in hold.reason
        first.refresh_from_db()
        second.refresh_from_db()
        # Whoever answered was not ACS, so nothing was said about this
        # order: it still waits for ACS, with nothing for staff to fix.
        assert first.voucher_request_unknown_at is None
        assert first.voucher_request_held_at == held_since
        assert "mint_started_at" not in first.metadata
        assert str(status) in first.metadata["last_error"]["error"]
        alerted.assert_not_called()
        assert second.voucher_request_held_at is not None
        # The other held orders are not sent into it.
        assert issue_held_acs_vouchers.run() == {
            "status": "held",
            "dispatched": 0,
        }
        assert acs.orders_requested().count(str(second.order_id)) == 0

        # Once ACS answers a read again both are issued, the other first.
        support.wait_is_over()
        issue_held_acs_vouchers.run()
        issue_held_acs_vouchers.run()

        first.refresh_from_db()
        second.refresh_from_db()
        assert first.voucher_no and second.voucher_no
        assert acs.orders_requested()[-2:] == [
            str(second.order_id),
            str(first.order_id),
        ]

    def test_an_http_error_for_an_order_that_was_not_held_is_staffs_to_send(
        self, acs, sent
    ):
        """No hold, no stamp: nothing sends this order again by itself,
        so staff are told, and told the truth: the address was not
        refused, the request only has to be sent again."""
        acs.create.append(support.response(429, text="<html>proxy</html>"))
        shipment = support.new_shipment()

        with patch(support.ALERT) as alerted:
            result = create_acs_voucher_for_order.run(shipment.order_id)

        assert result["status"] == "acs_api_error"
        shipment.refresh_from_db()
        assert shipment.voucher_request_held_at is None
        remedy = alerted.call_args.kwargs["remedy"]
        assert "address" not in remedy
        assert "Issue ACS voucher now" in remedy

    def test_a_refusal_by_acs_still_tells_staff_to_fix_the_address(
        self, acs, sent
    ):
        acs.create.append(
            support.answer({"Voucher_No": None, "Error_Message": "Λάθος ΤΚ"})
        )
        shipment = support.new_shipment()

        with patch(support.ALERT) as alerted:
            create_acs_voucher_for_order.run(shipment.order_id)

        assert "Fix the address" in alerted.call_args.kwargs["remedy"]

    def _held_order_sent_after_the_hold_ended(self, acs, answer):
        """The hold ended with the first order's voucher; the second held
        order is sent on the next tick, with no hold in force, and gets
        ``answer``."""
        first, second = self._one_request_first(acs)
        issue_held_acs_vouchers.run()
        first.refresh_from_db()
        assert first.voucher_no
        assert not AcsVoucherHold.objects.filter(ended_at__isnull=True).exists()
        acs.create.append(answer)

        with patch(support.ALERT) as alerted:
            result = issue_held_acs_vouchers.run()
            # And nothing sends it again on the ticks after.
            later = [issue_held_acs_vouchers.run() for _tick in range(2)]

        assert result == {"status": "open", "dispatched": 1}
        assert later == [{"status": "open", "dispatched": 0}] * 2
        assert acs.orders_requested().count(str(second.order_id)) == 1
        second.refresh_from_db()
        assert second.voucher_no is None
        assert second.voucher_request_held_at is None
        assert second.voucher_request_unknown_at is None
        assert "mint_started_at" not in second.metadata
        assert not AcsVoucherHold.objects.filter(ended_at__isnull=True).exists()
        alerted.assert_called_once()
        return alerted.call_args.kwargs

    @pytest.mark.parametrize("status", [400, 429])
    def test_an_http_error_for_a_held_order_with_no_hold_in_force_is_staffs(
        self, acs, sent, status
    ):
        """With no hold in force a held order's request is an ordinary
        request again. Its 4xx from something that is not ACS is handled
        like any order's: it leaves the sweep and staff are told once,
        or the same request would be repeated every tick with nobody
        told."""
        alert = self._held_order_sent_after_the_hold_ended(
            acs, support.response(status, text="<html>proxy</html>")
        )

        assert str(status) in alert["error"]
        assert "address" not in alert["remedy"]
        assert "Issue ACS voucher now" in alert["remedy"]

    def test_a_refusal_for_a_held_order_with_no_hold_in_force_is_staffs(
        self, acs, sent
    ):
        alert = self._held_order_sent_after_the_hold_ended(
            acs,
            support.answer({"Voucher_No": None, "Error_Message": "Λάθος ΤΚ"}),
        )

        assert "Fix the address" in alert["remedy"]

    def test_the_hold_says_whether_a_held_order_stays_held(self, acs, sent):
        assert (
            voucher_hold.record_no_answer("ACS HTTP 429", support.OTHER)
            is False
        )

        support.lose_one_answer(acs)

        assert (
            voucher_hold.record_no_answer("ACS HTTP 429", support.OTHER) is True
        )
        # A hold that cannot be read: the order is kept for the next
        # tick, not dropped from the sweep on a failure of ours.
        with patch(
            "shipping_acs.voucher_hold._locked",
            side_effect=RuntimeError("no database"),
        ):
            assert (
                voucher_hold.record_no_answer("ACS HTTP 429", support.OTHER)
                is True
            )

    def test_an_http_error_without_a_hold_begins_none(self, acs, sent):
        acs.create.append(support.response(429, text="<html>proxy</html>"))
        shipment = support.new_shipment()

        result = create_acs_voucher_for_order.run(shipment.order_id)

        assert result["status"] == "acs_api_error"
        assert not AcsVoucherHold.objects.exists()

    def test_an_http_error_while_closed_is_not_a_failed_first_request(
        self, acs, sent
    ):
        support.lose_one_answer(acs)

        voucher_hold.record_no_answer("ACS HTTP 429", support.OTHER)

        assert support.open_hold().failed_trials == 0


class TestHeldPastTheRetryBudget:
    def test_the_sweep_issues_it_once_acs_answers(self, acs, sent):
        """The task's own retries (5, backoff capped at 600 s) end long
        before a real outage does. A held order does not use them: the
        sweep is its retry, however long the hold lasts."""
        support.lose_one_answer(acs)
        waiting = support.new_shipment()

        for _attempt in range(create_acs_voucher_for_order.max_retries + 2):
            result = create_acs_voucher_for_order.run(waiting.order_id)
            assert result["status"] == "voucher_request_held"
        for _tick in range(3):
            assert issue_held_acs_vouchers.run()["dispatched"] == 0
        assert acs.aliases() == [support.CREATE]

        support.wait_is_over()
        issue_held_acs_vouchers.run()

        waiting.refresh_from_db()
        assert waiting.voucher_no
        assert waiting.shipment_state == AcsShipmentState.NEW
        assert waiting.voucher_request_held_at is None
        assert waiting.voucher_request_unknown_at is None
        assert acs.orders_requested().count(str(waiting.order_id)) == 1

    def test_an_order_canceled_while_held_is_never_sent(self, acs, sent):
        support.lose_one_answer(acs)
        waiting = support.new_shipment()
        create_acs_voucher_for_order.run(waiting.order_id)
        waiting.order.status = OrderStatus.CANCELED
        waiting.order.save(update_fields=["status"])
        support.wait_is_over()

        issue_held_acs_vouchers.run()

        assert acs.orders_requested().count(str(waiting.order_id)) == 0

    def test_a_store_without_acs_is_skipped(self, acs):
        with patch("shipping_acs.config.is_configured", return_value=False):
            assert issue_held_acs_vouchers.run() == {
                "status": "skipped_unconfigured"
            }

    def test_the_schedule_runs_it_for_every_store(self, settings):
        entry = settings.CELERY_BEAT_SCHEDULE["issue-held-acs-vouchers"]

        assert entry["task"] == "tenant.tasks.fanout_issue_held_acs_vouchers"
        with patch("shipping_acs.tasks.fanout.run_for_all_tenants") as fan_out:
            fanout_issue_held_acs_vouchers.run()
        fan_out.assert_called_once_with(issue_held_acs_vouchers.name)


class TestStaffSayAcsAnswersAgain:
    @pytest.fixture
    def admin(self):
        return AcsVoucherHoldAdmin(AcsVoucherHold, AdminSite())

    @staticmethod
    def _post(user):
        request = RequestFactory().post("/", {"_form_submitted": "on"})
        request.user = user
        return request

    @pytest.fixture
    def staff(self):
        return get_user_model().objects.create_user(
            username="operator", email="operator@example.com", password="x"
        )

    def test_it_lets_one_request_go_without_the_wait(
        self, acs, sent, admin, staff
    ):
        support.lose_one_answer(acs)
        waiting = support.new_shipment()
        create_acs_voucher_for_order.run(waiting.order_id)
        hold = support.open_hold()

        with (
            patch.object(admin, "has_change_permission", return_value=True),
            patch.object(admin, "message_user"),
        ):
            response = admin.allow_one_request(
                self._post(staff), object_id=str(hold.pk)
            )

        assert response.status_code == 200
        assert response.headers["HX-Redirect"].endswith(f"/{hold.pk}/change/")
        # No read first: staff are the evidence. One request went, ACS
        # answered it, the hold is over.
        assert acs.aliases() == [support.CREATE, support.CREATE]
        waiting.refresh_from_db()
        assert waiting.voucher_no
        hold.refresh_from_db()
        assert hold.ended_at is not None
        entry = LogEntry.objects.get(object_id=str(hold.pk))
        assert entry.user_id == staff.pk
        assert "one voucher request" in entry.get_change_message()

    def test_a_second_press_sends_nothing_and_says_so(
        self, acs, sent, admin, staff
    ):
        """One request is already allowed: nothing changes, so nothing is
        logged as done, nothing is dispatched and nothing is "being
        sent"."""
        support.lose_one_answer(acs)
        waiting = support.new_shipment()
        create_acs_voucher_for_order.run(waiting.order_id)
        hold = support.open_hold()
        assert voucher_hold.allow_trial()

        with (
            patch.object(admin, "has_change_permission", return_value=True),
            patch.object(admin, "message_user") as told,
            patch.object(tenant_celery, "dispatch_on_commit") as dispatched,
        ):
            admin.allow_one_request(self._post(staff), object_id=str(hold.pk))

        dispatched.assert_not_called()
        assert not LogEntry.objects.exists()
        assert "already" in str(told.call_args.args[1])
        assert told.call_args.args[2] == messages.WARNING
        assert acs.aliases() == [support.CREATE]

    def test_it_asks_before_it_does_anything(self, acs, sent, admin, staff):
        support.lose_one_answer(acs)
        hold = support.open_hold()
        request = RequestFactory().get("/")
        request.user = staff

        with patch.object(admin, "has_change_permission", return_value=True):
            response = admin.allow_one_request(request, object_id=str(hold.pk))

        assert response.status_code == 200
        hold.refresh_from_db()
        assert hold.trial_allowed_at is None
        assert not LogEntry.objects.exists()

    def test_it_needs_the_change_permission(self, acs, sent, admin, staff):
        support.lose_one_answer(acs)
        hold = support.open_hold()

        with (
            patch.object(admin, "has_change_permission", return_value=False),
            pytest.raises(PermissionDenied),
        ):
            admin.allow_one_request(self._post(staff), object_id=str(hold.pk))

        hold.refresh_from_db()
        assert hold.trial_allowed_at is None

    def test_a_hold_that_already_ended_is_left_alone(
        self, acs, sent, admin, staff
    ):
        support.lose_one_answer(acs)
        hold = support.open_hold()
        AcsVoucherHold.objects.filter(pk=hold.pk).update(
            ended_at=timezone.now()
        )

        with (
            patch.object(admin, "has_change_permission", return_value=True),
            patch.object(admin, "message_user") as told,
        ):
            admin.allow_one_request(self._post(staff), object_id=str(hold.pk))

        assert "no longer" in str(told.call_args.args[1])
        assert not LogEntry.objects.exists()

    def test_the_list_says_which_state_a_hold_is_in(self, acs, sent, admin):
        support.lose_one_answer(acs)
        assert admin.state(support.open_hold()) == "Held: nothing is sent"

        waiting = support.new_shipment()
        create_acs_voucher_for_order.run(waiting.order_id)
        assert voucher_hold.allow_trial()
        assert admin.state(support.open_hold()) == "One request first"

        AcsShipment.objects.filter(pk=waiting.pk).update(
            voucher_request_held_at=None
        )
        assert (
            admin.state(support.open_hold())
            == "No request waits: the next one goes alone"
        )

    def test_holds_are_not_added_edited_or_deleted_by_hand(self, admin, staff):
        request = RequestFactory().get("/")
        request.user = staff

        assert not admin.has_add_permission(request)
        assert not admin.has_delete_permission(request)
        editable = set(admin.get_fields(request)) - set(
            admin.get_readonly_fields(request)
        )
        assert not editable
