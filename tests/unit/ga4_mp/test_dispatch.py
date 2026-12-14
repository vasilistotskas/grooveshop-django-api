"""When ``ga4_mp`` sends, skips and retries.

Covers ``src/ga4_mp/tasks.py`` and ``signals.py``: each reason a paid order
sends nothing, one send per order however often the task runs, retry only
when no HTTP answer came back, and a non-2xx answer logged as failed and
never retried. ``requests.post``, the HTTP call, is the only thing mocked.
"""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
import requests
from django.conf import settings
from djmoney.money import Money

from core.order_event_log import EventStatus
from core.retry import TRANSIENT_DB_ERRORS
from ga4_mp.exceptions import Ga4MpTransientError
from ga4_mp.models import Ga4MpEventLog, Ga4MpSkipReason
from ga4_mp.tasks import dispatch_purchase_event
from order.signals import order_created, order_paid
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from tests.unit.ga4_mp.conftest import (
    API_SECRET,
    MEASUREMENT_ID,
    ga4_order,
    micros_ago,
    set_switch,
    store_stand_in,
)
from tests.utils.staff import store_tenant

pytestmark = pytest.mark.django_db


class TestNothingIsSent:
    """A store that has not opted in writes no row: the INFO log says why."""

    def test_the_switch_off(self, bind_tenant, post):
        bind_tenant(store_stand_in())
        set_switch(False)
        order = ga4_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        assert not Ga4MpEventLog.objects.exists()

    @pytest.mark.parametrize(
        "credentials",
        [
            {"ga_tracking_id": ""},
            {"ga4_api_secret": ""},
        ],
        ids=["no id", "no secret"],
    )
    def test_a_store_without_its_id_or_secret(
        self, bind_tenant, post, credentials
    ):
        bind_tenant(store_stand_in(**credentials))
        set_switch(True)
        order = ga4_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        assert not Ga4MpEventLog.objects.exists()

    def test_a_suspended_store(self, bind_tenant, post):
        bind_tenant(store_stand_in(is_suspended=True))
        set_switch(True)
        order = ga4_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        assert not Ga4MpEventLog.objects.exists()

    def test_an_order_without_a_ga4_context_is_logged_skipped(
        self, ga4_store, post
    ):
        order = ga4_order(metadata={})

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = Ga4MpEventLog.objects.get(order=order)
        assert row.status == EventStatus.SKIPPED
        assert row.skip_reason == Ga4MpSkipReason.NO_CONTEXT
        assert row.http_status is None

    @pytest.mark.parametrize(
        ("paid_ago", "sent"),
        [({"hours": 73}, False), ({"hours": 71}, True)],
        ids=["73 hours: too old", "71 hours: sent"],
    )
    def test_the_72_hour_rule(self, ga4_store, post, paid_ago, sent):
        order = ga4_order()

        dispatch_purchase_event.run(order.pk, micros_ago(**paid_ago))

        row = Ga4MpEventLog.objects.get(order=order)
        if sent:
            post.assert_called_once()
            assert row.status == EventStatus.SENT
        else:
            post.assert_not_called()
            assert row.status == EventStatus.SKIPPED
            assert row.skip_reason == Ga4MpSkipReason.TOO_OLD

    def test_an_order_that_vanished(self, ga4_store, post):
        dispatch_purchase_event.run(999_999_999, micros_ago(minutes=1))

        post.assert_not_called()
        assert not Ga4MpEventLog.objects.exists()


class TestOneSendPerOrder:
    def test_a_second_run_for_the_same_order_sends_nothing(
        self, ga4_store, post
    ):
        order = ga4_order()
        dispatch_purchase_event.run(order.pk, micros_ago(minutes=2))

        # The second ``order_paid`` carries its own, later moment.
        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()
        assert Ga4MpEventLog.objects.filter(order=order).count() == 1

    def test_a_skipped_order_stays_skipped(self, ga4_store, post):
        order = ga4_order(metadata={})
        dispatch_purchase_event.run(order.pk, micros_ago(minutes=2))

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        assert Ga4MpEventLog.objects.get(order=order).skip_reason == (
            Ga4MpSkipReason.NO_CONTEXT
        )

    def test_order_paid_queues_one_task_with_the_moment_it_was_paid(
        self, ga4_store
    ):
        order = ga4_order()
        order.pay_way = PayWayFactory(settlement=PaySettlement.ONLINE)
        order.save(update_fields=["pay_way"])

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            before = micros_ago(seconds=0)
            order_paid.send(sender=type(order), order=order)
            after = micros_ago(seconds=0)

        # ``google_ads_dm`` queues its own task on the same signal.
        ours = [
            call
            for call in queue.call_args_list
            if call.args[0] is dispatch_purchase_event
        ]
        assert len(ours) == 1
        args = ours[0].args[1]
        assert args[0] == order.pk
        assert before <= args[1] <= after
        assert ours[0].kwargs == {}

    def test_an_order_paid_offline_ignores_order_paid(self, ga4_store):
        order = ga4_order()
        order.pay_way = PayWayFactory(settlement=PaySettlement.COURIER_CASH)
        order.save(update_fields=["pay_way"])

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            order_paid.send(sender=type(order), order=order)

        queue.assert_not_called()

    def test_an_order_paid_offline_is_sent_when_it_is_placed(self, ga4_store):
        order = ga4_order()
        order.pay_way = PayWayFactory(settlement=PaySettlement.COURIER_CASH)
        order.save(update_fields=["pay_way"])

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            order_created.send(sender=type(order), order=order)

        # ``google_ads_dm`` queues its own task on the same signal.
        ours = [
            call
            for call in queue.call_args_list
            if call.args[0] is dispatch_purchase_event
        ]
        assert [call.args[1][0] for call in ours] == [order.pk]

    def test_an_order_paid_online_waits_for_its_payment(self, ga4_store):
        order = ga4_order()
        order.pay_way = PayWayFactory(settlement=PaySettlement.ONLINE)
        order.save(update_fields=["pay_way"])

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            order_created.send(sender=type(order), order=order)

        assert not [
            call
            for call in queue.call_args_list
            if call.args[0] is dispatch_purchase_event
        ]


class TestRetry:
    def test_only_an_unanswered_request_or_a_database_blip_is_retried(self):
        assert dispatch_purchase_event.autoretry_for == (
            Ga4MpTransientError,
            *TRANSIENT_DB_ERRORS,
        )
        assert dispatch_purchase_event.max_retries == 5

    @pytest.mark.parametrize(
        "error",
        [
            requests.ConnectionError(f"https://x/?api_secret={API_SECRET}"),
            requests.ConnectTimeout(f"https://x/?api_secret={API_SECRET}"),
            requests.ReadTimeout(f"https://x/?api_secret={API_SECRET}"),
        ],
        ids=["connection error", "connect timeout", "read timeout"],
    )
    def test_no_answer_leaves_the_row_pending_for_the_retry(
        self, ga4_store, post, error
    ):
        order = ga4_order()
        post.side_effect = error

        with pytest.raises(Ga4MpTransientError) as raised:
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = Ga4MpEventLog.objects.get(order=order)
        assert row.status == EventStatus.PENDING
        assert row.http_status is None
        # The ``requests`` message quotes the URL, which holds the secret.
        for text in (row.error_message, str(raised.value)):
            assert API_SECRET not in text
        assert raised.value.__cause__ is None
        assert raised.value.__suppress_context__

    def test_the_retry_sends_and_flips_the_row_to_sent(self, ga4_store, post):
        order = ga4_order()
        paid_at = micros_ago(minutes=1)
        post.side_effect = requests.ConnectionError("down")
        with pytest.raises(Ga4MpTransientError):
            dispatch_purchase_event.run(order.pk, paid_at)
        post.side_effect = None
        post.return_value = Mock(status_code=204)

        dispatch_purchase_event.run(order.pk, paid_at)

        assert post.call_count == 2
        row = Ga4MpEventLog.objects.get(order=order)
        assert row.status == EventStatus.SENT
        assert row.http_status == 204
        assert row.error_message == ""

    def test_the_last_attempt_ends_the_row_failed(self, db, post):
        # Applied as a worker applies it, in a real store: only then does the
        # task carry the retry count it reads.
        store = store_tenant(
            "ga4_store",
            ga_tracking_id=MEASUREMENT_ID,
            ga4_api_secret=API_SECRET,
        )
        set_switch(True)
        order = ga4_order()
        post.side_effect = requests.Timeout("slow")

        with pytest.raises(Ga4MpTransientError):
            dispatch_purchase_event.apply(
                (order.pk, micros_ago(minutes=1)),
                retries=dispatch_purchase_event.max_retries,
                headers={"_schema_name": store.schema_name},
                throw=True,
            )

        row = Ga4MpEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == "No answer from Google Analytics (Timeout)"


class TestAnAnswerEndsTheTask:
    @pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 503])
    def test_a_non_2xx_is_logged_failed_and_not_retried(
        self, ga4_store, post, status
    ):
        order = ga4_order()
        post.return_value = Mock(status_code=status)

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()
        row = Ga4MpEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.http_status == status
        assert row.error_message == (f"Google Analytics answered HTTP {status}")

    def test_a_failed_order_is_not_sent_again(self, ga4_store, post):
        order = ga4_order()
        post.return_value = Mock(status_code=400)
        dispatch_purchase_event.run(order.pk, micros_ago(minutes=2))

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()

    @pytest.mark.parametrize("status", [200, 204])
    def test_any_2xx_is_sent(self, ga4_store, post, status):
        order = ga4_order()
        post.return_value = Mock(status_code=status)

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = Ga4MpEventLog.objects.get(order=order)
        assert row.status == EventStatus.SENT
        assert row.http_status == status

    def test_a_request_that_cannot_be_made_is_failed_without_a_retry(
        self, ga4_store, post
    ):
        order = ga4_order()
        post.side_effect = requests.exceptions.InvalidURL(f"bad {API_SECRET}")

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = Ga4MpEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert API_SECRET not in row.error_message
        assert settings.GA4_MP_ENDPOINT

    def test_broken_discount_snapshots_end_failed_without_a_retry(
        self, ga4_store, post
    ):
        order = ga4_order()
        order.discount_amount = Money("10.00", "EUR")
        order.save(update_fields=["discount_amount"])

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = Ga4MpEventLog.objects.get(order=order)
        assert row.status == Ga4MpEventStatus.FAILED
        assert row.http_status is None
        assert "discount snapshots" in row.error_message
