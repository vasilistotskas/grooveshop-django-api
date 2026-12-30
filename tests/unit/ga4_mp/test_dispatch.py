"""When ``ga4_mp`` sends, skips and retries.

Covers ``src/ga4_mp/tasks.py`` and ``signals.py``: each reason a paid order
sends nothing, one send per order however often the task runs, retry only
when no HTTP answer came back, and a non-2xx answer logged as failed and
never retried. ``requests.post``, the HTTP call, is the only thing mocked.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
import requests
from django.conf import settings
from django.db import OperationalError
from django.utils import timezone
from djmoney.money import Money

from core import celery_app
from core.order_event_log import EventStatus
from core.retry import TRANSIENT_DB_ERRORS
from ga4_mp.exceptions import Ga4MpTransientError
from ga4_mp.models import Ga4MpEventLog, Ga4MpSkipReason
from ga4_mp.tasks import dispatch_purchase_event
from order.signals import order_created, order_paid
from pay_way.enum.settlement import PaySettlement
from tests.unit.ga4_mp.conftest import (
    API_SECRET,
    MEASUREMENT_ID,
    ga4_order,
    micros_ago,
    set_switch,
    store_stand_in,
)
from tests.utils.celery import autoretry_for
from tests.utils.concurrency import lock_held_elsewhere
from tests.utils.dispatch import trace_attempt
from tests.utils.orders import pay_way_for, switch_pay_way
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
        order = ga4_order(pay_way=pay_way_for(PaySettlement.ONLINE))

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            before = micros_ago(seconds=0)
            order_paid.send(sender=type(order), order=order)
            after = micros_ago(seconds=0)

        # ``google_ads_dm`` queues its own task on the same signal.
        ours = _our_tasks(queue)
        assert len(ours) == 1
        args = ours[0].args[1]
        assert args[0] == order.pk
        assert before <= args[1] <= after
        assert ours[0].kwargs == {}

    def test_an_order_placed_offline_ignores_order_paid(self, ga4_store):
        order = ga4_order(pay_way=pay_way_for(PaySettlement.COURIER_CASH))

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            order_paid.send(sender=type(order), order=order)

        assert _our_tasks(queue) == []

    def test_an_order_placed_offline_is_sent_when_it_is_placed(self, ga4_store):
        order = ga4_order(pay_way=pay_way_for(PaySettlement.COURIER_CASH))

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            order_created.send(sender=type(order), order=order)

        assert [call.args[1][0] for call in _our_tasks(queue)] == [order.pk]

    def test_an_order_placed_online_waits_for_its_payment(self, ga4_store):
        order = ga4_order(pay_way=pay_way_for(PaySettlement.ONLINE))

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            order_created.send(sender=type(order), order=order)

        assert _our_tasks(queue) == []

    def test_an_order_switched_to_an_offline_pay_way_is_sent_when_paid(
        self, ga4_store
    ):
        """Placed online (nothing sent when placed), moved by staff to bank
        transfer, then confirmed paid: neither event reported it before the
        order kept how it was placed."""
        order = ga4_order(pay_way=pay_way_for(PaySettlement.ONLINE))

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            order_created.send(sender=type(order), order=order)
            switch_pay_way(order, PaySettlement.OFFLINE_TRANSFER)
            order_paid.send(sender=type(order), order=order)

        assert [call.args[1][0] for call in _our_tasks(queue)] == [order.pk]

    def test_an_order_switched_to_an_online_pay_way_is_sent_once(
        self, ga4_store
    ):
        """Placed offline (sent when placed), then moved to an online pay
        way and paid: the payment does not report it a second time."""
        order = ga4_order(pay_way=pay_way_for(PaySettlement.COURIER_CASH))

        with patch("ga4_mp.tasks.tenant_celery.dispatch_on_commit") as queue:
            order_created.send(sender=type(order), order=order)
            switch_pay_way(order, PaySettlement.ONLINE)
            order_paid.send(sender=type(order), order=order)

        assert [call.args[1][0] for call in _our_tasks(queue)] == [order.pk]


def _our_tasks(queue):
    """The calls that queue this app's task: ``google_ads_dm`` queues its own
    on the same signals."""
    return [
        call
        for call in queue.call_args_list
        if call.args[0] is dispatch_purchase_event
    ]


class TestRetry:
    def test_only_an_unanswered_request_or_a_database_blip_is_retried(self):
        assert autoretry_for(dispatch_purchase_event) == (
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

    def test_final_database_failure_queues_mark_failed_in_store_schema(
        self, db, caplog
    ):
        store = store_tenant(
            "ga4_db_fail_store",
            ga_tracking_id=MEASUREMENT_ID,
            ga4_api_secret=API_SECRET,
        )
        set_switch(True)
        order = ga4_order()
        Ga4MpEventLog.objects.create(order=order, status=EventStatus.PENDING)

        with (
            caplog.at_level("ERROR", logger="core.monitored_task"),
            patch(
                "ga4_mp.tasks._send_once",
                side_effect=OperationalError("connection refused"),
            ),
            patch(
                "core.order_event_log.mark_order_event_log_failed.apply_async"
            ) as queue,
        ):
            result = dispatch_purchase_event.apply(
                (order.pk, micros_ago(minutes=1)),
                retries=dispatch_purchase_event.max_retries,
                headers={"_schema_name": store.schema_name},
                throw=False,
            )

        assert result.failed()
        assert isinstance(result.result, OperationalError)
        assert any(
            f"Task {dispatch_purchase_event.name} failed." in record.message
            for record in caplog.records
        )
        queue.assert_called_once_with(
            kwargs={
                "model_label": "ga4_mp.Ga4MpEventLog",
                "order_id": order.pk,
                "error_message": "connection refused",
            },
            headers={"_schema_name": store.schema_name},
        )

    def test_final_database_failure_flips_pending_row_to_failed(self, db):
        store = store_tenant(
            "ga4_db_fail_e2e",
            ga_tracking_id=MEASUREMENT_ID,
            ga4_api_secret=API_SECRET,
        )
        set_switch(True)
        order = ga4_order()
        row = Ga4MpEventLog.objects.create(
            order=order, status=EventStatus.PENDING
        )

        with patch(
            "ga4_mp.tasks._send_once",
            side_effect=OperationalError("db gone"),
        ):
            result = dispatch_purchase_event.apply(
                (order.pk, micros_ago(minutes=1)),
                retries=dispatch_purchase_event.max_retries,
                headers={"_schema_name": store.schema_name},
                throw=False,
            )

        assert result.failed()
        row.refresh_from_db()
        assert row.status == EventStatus.FAILED
        assert row.error_message == "db gone"

    def test_retryable_database_failure_with_retries_left_queues_nothing(
        self, db
    ):
        store = store_tenant(
            "ga4_db_retry_store",
            ga_tracking_id=MEASUREMENT_ID,
            ga4_api_secret=API_SECRET,
        )
        set_switch(True)
        order = ga4_order()
        row = Ga4MpEventLog.objects.create(
            order=order, status=EventStatus.PENDING
        )

        with (
            patch(
                "ga4_mp.tasks._send_once",
                side_effect=OperationalError("brief blip"),
            ),
            patch.object(dispatch_purchase_event, "apply_async") as reschedule,
            patch(
                "core.order_event_log.mark_order_event_log_failed.apply_async"
            ) as mark_failed,
        ):
            ret = trace_attempt(
                store,
                dispatch_purchase_event,
                (order.pk, micros_ago(minutes=1)),
                retries=0,
            )

        assert ret.info.state == "RETRY"
        reschedule.assert_called_once()
        mark_failed.assert_not_called()
        row.refresh_from_db()
        assert row.status == EventStatus.PENDING
        assert row.error_message == ""

    def test_delayed_pending_row_is_not_cut_short_by_a_sweep(
        self, ga4_store, post
    ):
        assert "fail-stale-pending-ga4-mp-events" not in (
            settings.CELERY_BEAT_SCHEDULE
        )
        assert (
            "ga4_mp.tasks.fail_stale_pending_ga4_mp_events"
            not in celery_app.tasks
        )
        order = ga4_order()
        row = Ga4MpEventLog.objects.create(
            order=order, status=EventStatus.PENDING
        )
        old_time = timezone.now() - timedelta(hours=24)
        Ga4MpEventLog.objects.filter(pk=row.pk).update(updated_at=old_time)

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()
        row.refresh_from_db()
        assert row.status == EventStatus.SENT
        assert row.http_status == 204


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("retries", "state"),
    [(0, "RETRY"), (dispatch_purchase_event.max_retries, "FAILURE")],
    ids=["retries left", "retries run out"],
)
def test_a_copy_that_never_held_the_lock_leaves_the_row_to_the_holder(
    post, retries, state
):
    store = store_tenant(
        "ga4_locked_store",
        ga_tracking_id=MEASUREMENT_ID,
        ga4_api_secret=API_SECRET,
    )
    set_switch(True)
    order = ga4_order()
    row, _ = Ga4MpEventLog.objects.get_or_create(order=order)

    with (
        patch.object(dispatch_purchase_event, "apply_async"),
        patch(
            "core.order_event_log.mark_order_event_log_failed.apply_async"
        ) as mark_failed,
        lock_held_elsewhere(f"ga4_mp.order:{store.schema_name}:{order.pk}"),
    ):
        ret = trace_attempt(
            store,
            dispatch_purchase_event,
            (order.pk, micros_ago(minutes=1)),
            retries=retries,
        )

    assert ret.info.state == state
    mark_failed.assert_not_called()
    post.assert_not_called()
    row.refresh_from_db()
    assert row.status == EventStatus.PENDING


def test_a_last_attempt_that_failed_before_the_lock_leaves_the_row(post):
    """The database fails before the attempt takes the order's send lock:
    another copy may hold the row and still be retrying, so this one does
    not end it."""
    store = store_tenant(
        "ga4_prelock_store",
        ga_tracking_id=MEASUREMENT_ID,
        ga4_api_secret=API_SECRET,
    )
    set_switch(True)
    order = ga4_order()
    row, _ = Ga4MpEventLog.objects.get_or_create(order=order)

    with (
        patch.object(dispatch_purchase_event, "apply_async") as reschedule,
        patch(
            "core.order_event_log.mark_order_event_log_failed.apply_async"
        ) as mark_failed,
        patch(
            "ga4_mp.tasks.is_ga4_mp_enabled",
            side_effect=OperationalError("db gone"),
        ),
    ):
        ret = trace_attempt(
            store,
            dispatch_purchase_event,
            (order.pk, micros_ago(minutes=1)),
            retries=dispatch_purchase_event.max_retries,
        )

    assert ret.info.state == "FAILURE"
    reschedule.assert_not_called()
    mark_failed.assert_not_called()
    post.assert_not_called()
    row.refresh_from_db()
    assert row.status == EventStatus.PENDING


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
        assert row.status == EventStatus.FAILED
        assert row.http_status is None
        assert "discount snapshots" in row.error_message
