"""When ``google_ads_dm`` sends, skips and retries.

Covers ``src/google_ads_dm/tasks.py``, ``client.py`` and ``signals.py``: each
reason a paid order sends nothing, one send per order however often the task
runs, retry when no HTTP answer came back or Google's answer is one it says to
retry, any other non-2xx answer logged as failed and never retried, and the access token and key never in a log or an
error. ``requests.post`` and the Google credentials are the only things
mocked.
"""

from __future__ import annotations

import logging
import pickle
from contextlib import contextmanager
from unittest.mock import patch

import pytest
import requests
from django.db import OperationalError
from google.auth import exceptions as google_auth_exceptions

from core.order_event_log import EventStatus
from core.retry import TRANSIENT_DB_ERRORS
from google_ads_dm import client
from google_ads_dm.exceptions import GoogleAdsDmTransientError
from google_ads_dm.models import GoogleAdsDmEventLog, GoogleAdsDmSkipReason
from google_ads_dm.tasks import dispatch_purchase_event
from order.signals import order_created, order_paid
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from tests.unit.google_ads_dm.conftest import (
    ACCESS_TOKEN,
    ACTION_ID,
    CUSTOMER_ID,
    EMAIL,
    GCLID,
    PRIVATE_KEY,
    ads_context,
    ads_order,
    answer,
    google_error,
    micros_ago,
    quota_info,
    set_switch,
    store_stand_in,
)
from tests.utils.concurrency import lock_held_elsewhere
from tests.utils.dispatch import trace_attempt
from tests.utils.staff import store_tenant

pytestmark = pytest.mark.django_db


class TestNothingIsSent:
    """A store that has not opted in writes no row: the INFO log says why."""

    def test_the_switch_off(self, bind_tenant, credentials, post):
        bind_tenant(store_stand_in())
        set_switch(False)
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        assert not GoogleAdsDmEventLog.objects.exists()

    def test_a_platform_without_its_service_account_key(
        self, bind_tenant, post, settings
    ):
        settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON = ""
        bind_tenant(store_stand_in())
        set_switch(True)
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        assert not GoogleAdsDmEventLog.objects.exists()

    @pytest.mark.parametrize(
        "ids",
        [
            {"google_ads_customer_id": ""},
            {"google_ads_purchase_conversion_action_id": ""},
        ],
        ids=["no customer id", "no conversion action id"],
    )
    def test_a_store_without_its_ids(self, bind_tenant, credentials, post, ids):
        bind_tenant(store_stand_in(**ids))
        set_switch(True)
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        assert not GoogleAdsDmEventLog.objects.exists()

    def test_a_suspended_store(self, bind_tenant, credentials, post):
        bind_tenant(store_stand_in(is_suspended=True))
        set_switch(True)
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        assert not GoogleAdsDmEventLog.objects.exists()

    def test_an_order_that_vanished(self, ads_store, post):
        dispatch_purchase_event.run(999_999_999, micros_ago(minutes=1))

        post.assert_not_called()
        assert not GoogleAdsDmEventLog.objects.exists()


class TestSkippedOrders:
    def test_an_order_without_a_context_is_logged_skipped(
        self, ads_store, post
    ):
        order = ads_order(metadata={})

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.SKIPPED
        assert row.skip_reason == GoogleAdsDmSkipReason.NO_CONTEXT

    def test_no_click_and_no_consent_to_send_the_email_is_skipped(
        self, ads_store, post
    ):
        context = ads_context(ad_user_data=False)
        del context["gclid"]
        order = ads_order(metadata={"google_ads": context})

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.SKIPPED
        assert row.skip_reason == GoogleAdsDmSkipReason.NO_IDENTIFIER

    def test_a_click_id_alone_is_enough_without_ad_user_data(
        self, ads_store, post
    ):
        order = ads_order(
            metadata={"google_ads": ads_context(ad_user_data=False)}
        )

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()
        body = post.call_args.kwargs["json"]
        assert body["events"][0]["adIdentifiers"] == {"gclid": GCLID}
        assert "userData" not in body["events"][0]

    def test_consent_alone_with_the_email_is_enough_without_a_click(
        self, ads_store, post
    ):
        context = ads_context()
        del context["gclid"]
        order = ads_order(metadata={"google_ads": context})

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()
        assert "userData" in post.call_args.kwargs["json"]["events"][0]


class TestTheRequest:
    def test_one_post_with_the_bearer_token_and_the_body(
        self, ads_store, post, settings
    ):
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        (method, url), kwargs = post.call_args
        assert method == "POST"
        assert url == "https://datamanager.googleapis.com/v1/events:ingest"
        assert kwargs["headers"]["authorization"] == f"Bearer {ACCESS_TOKEN}"
        assert kwargs["timeout"] == settings.GOOGLE_ADS_DM_TIMEOUT_SECONDS
        destination = kwargs["json"]["destinations"][0]
        assert destination["operatingAccount"]["accountId"] == CUSTOMER_ID
        assert destination["productDestinationId"] == ACTION_ID
        assert "validateOnly" not in kwargs["json"]
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.SENT
        assert row.http_status == 200

    def test_validate_only_is_added_by_the_client(self, ads_store, post):
        client.send({"events": []}, validate_only=True)

        assert post.call_args.kwargs["json"] == {
            "events": [],
            "validateOnly": True,
        }

    def test_the_logged_payload_has_no_click_id_or_hash(self, ads_store, post):
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert "adIdentifiers" not in row.payload["events"][0]
        assert "userData" not in row.payload["events"][0]
        assert GCLID not in str(row.payload)


class TestTheToken:
    def test_it_is_refreshed_once_while_it_stays_valid(
        self, ads_store, credentials, post
    ):
        first, second = ads_order(), ads_order()

        dispatch_purchase_event.run(first.pk, micros_ago(minutes=2))
        dispatch_purchase_event.run(second.pk, micros_ago(minutes=1))

        assert post.call_count == 2
        credentials.refresh_attempts.assert_called_once()
        credentials.build.assert_called_once()

    def test_it_is_refreshed_again_once_it_expired(
        self, ads_store, credentials, post
    ):
        first, second = ads_order(), ads_order()
        dispatch_purchase_event.run(first.pk, micros_ago(minutes=2))
        credentials.expire()

        dispatch_purchase_event.run(second.pk, micros_ago(minutes=1))

        assert credentials.refresh_attempts.call_count == 2

    def test_the_token_request_is_bounded_by_the_platform_timeout(
        self, ads_store, credentials, post, settings
    ):
        dispatch_purchase_event.run(ads_order().pk, micros_ago(minutes=1))

        # ``AuthorizedSession`` gives the refresh the request's own timeout.
        (auth_request,) = credentials.refresh_attempts.call_args.args
        assert auth_request.keywords == {
            "timeout": settings.GOOGLE_ADS_DM_TIMEOUT_SECONDS
        }

    def test_a_401_refreshes_the_token_and_sends_the_request_again(
        self, ads_store, credentials, post
    ):
        order = ads_order()
        post.side_effect = [answer(401), answer(200, {"requestId": "req-1"})]

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert post.call_count == 2
        assert credentials.refresh_attempts.call_count == 2
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.SENT
        assert row.request_id == "req-1"

    def test_a_401_that_stays_a_401_ends_failed(
        self, ads_store, credentials, post
    ):
        order = ads_order()
        post.return_value = answer(401)

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        # The first send and ``max_refresh_attempts`` (2) resends.
        assert post.call_count == 3
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.http_status == 401

    def test_the_credentials_ask_for_the_data_manager_scope(
        self, ads_store, credentials, post
    ):
        dispatch_purchase_event.run(ads_order().pk, micros_ago(minutes=1))

        assert credentials.build.call_args.kwargs["scopes"] == [
            "https://www.googleapis.com/auth/datamanager"
        ]

    def test_no_answer_from_the_token_endpoint_is_retried(
        self, ads_store, credentials, post
    ):
        order = ads_order()
        credentials.refresh_attempts.side_effect = (
            google_auth_exceptions.TransportError(f"down {ACCESS_TOKEN}")
        )

        with pytest.raises(GoogleAdsDmTransientError):
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.PENDING
        assert ACCESS_TOKEN not in row.error_message

    def test_a_refused_token_request_fails_without_a_retry(
        self, ads_store, credentials, post
    ):
        order = ads_order()
        credentials.refresh_attempts.side_effect = (
            google_auth_exceptions.RefreshError(f"invalid_grant {PRIVATE_KEY}")
        )

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert PRIVATE_KEY not in row.error_message

    def test_a_token_refusal_google_auth_would_retry_is_retried(
        self, ads_store, credentials, post
    ):
        order = ads_order()
        # As ``google.oauth2._client`` raises it for a token endpoint that
        # answered 500 or ``temporarily_unavailable``.
        credentials.refresh_attempts.side_effect = (
            google_auth_exceptions.RefreshError(
                f"server_error {PRIVATE_KEY}", retryable=True
            )
        )

        with pytest.raises(GoogleAdsDmTransientError) as raised:
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.PENDING
        assert row.error_message == (
            "Google's token endpoint refused the token request, to retry"
        )
        assert raised.value.answer is None
        assert raised.value.__suppress_context__

    @pytest.mark.parametrize("key", ["not json", "[1, 2]", "{}"])
    def test_a_key_that_is_not_a_service_account_key_fails_without_a_retry(
        self, bind_tenant, db, post, settings, key
    ):
        settings.GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON = key
        client._session.cache_clear()
        bind_tenant(store_stand_in())
        set_switch(True)
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == (
            "GOOGLE_DATA_MANAGER_SERVICE_ACCOUNT_JSON is not a service "
            "account key"
        )
        client._session.cache_clear()

    def test_neither_the_token_nor_the_key_reaches_a_log_or_the_row(
        self, ads_store, post, caplog
    ):
        order = ads_order()
        post.return_value = answer(403)

        with caplog.at_level(logging.DEBUG):
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = GoogleAdsDmEventLog.objects.get(order=order)
        everything = caplog.text + row.error_message + str(row.payload)
        for secret in (ACCESS_TOKEN, PRIVATE_KEY, EMAIL):
            assert secret not in everything
        assert "refused with HTTP 403" in caplog.text


class TestOneSendPerOrder:
    def test_a_second_run_for_the_same_order_sends_nothing(
        self, ads_store, post
    ):
        order = ads_order()
        dispatch_purchase_event.run(order.pk, micros_ago(minutes=2))

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()
        assert GoogleAdsDmEventLog.objects.filter(order=order).count() == 1

    def test_a_skipped_order_stays_skipped(self, ads_store, post):
        order = ads_order(metadata={})
        dispatch_purchase_event.run(order.pk, micros_ago(minutes=2))

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        assert GoogleAdsDmEventLog.objects.get(order=order).skip_reason == (
            GoogleAdsDmSkipReason.NO_CONTEXT
        )

    def test_order_paid_queues_one_task_with_the_moment_it_was_paid(
        self, ads_store
    ):
        order = ads_order()
        order.pay_way = PayWayFactory(settlement=PaySettlement.ONLINE)
        order.save(update_fields=["pay_way"])

        with patch(
            "google_ads_dm.tasks.tenant_celery.dispatch_on_commit"
        ) as queue:
            before = micros_ago(seconds=0)
            order_paid.send(sender=type(order), order=order)
            after = micros_ago(seconds=0)

        # ``ga4_mp`` queues its own task on the same signal.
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

    def test_an_order_paid_offline_ignores_order_paid(self, ads_store):
        order = ads_order()
        order.pay_way = PayWayFactory(settlement=PaySettlement.COURIER_CASH)
        order.save(update_fields=["pay_way"])

        with patch(
            "google_ads_dm.tasks.tenant_celery.dispatch_on_commit"
        ) as queue:
            order_paid.send(sender=type(order), order=order)

        assert not [
            call
            for call in queue.call_args_list
            if call.args[0] is dispatch_purchase_event
        ]

    @pytest.mark.parametrize(
        ("settlement", "queued"),
        [(PaySettlement.COURIER_CASH, True), (PaySettlement.ONLINE, False)],
        ids=["paid offline: sent when placed", "paid online: waits"],
    )
    def test_order_created_queues_only_an_order_paid_offline(
        self, ads_store, settlement, queued
    ):
        order = ads_order()
        order.pay_way = PayWayFactory(settlement=settlement)
        order.save(update_fields=["pay_way"])

        with patch(
            "google_ads_dm.tasks.tenant_celery.dispatch_on_commit"
        ) as queue:
            order_created.send(sender=type(order), order=order)

        ours = [
            call.args[1][0]
            for call in queue.call_args_list
            if call.args[0] is dispatch_purchase_event
        ]
        assert ours == ([order.pk] if queued else [])


class TestRetry:
    def test_only_an_unanswered_request_or_a_database_blip_is_retried(self):
        assert dispatch_purchase_event.autoretry_for == (
            GoogleAdsDmTransientError,
            *TRANSIENT_DB_ERRORS,
        )
        assert dispatch_purchase_event.max_retries == 5

    @pytest.mark.parametrize(
        "error",
        [
            requests.ConnectionError(f"Bearer {ACCESS_TOKEN}"),
            requests.ConnectTimeout(f"Bearer {ACCESS_TOKEN}"),
            requests.ReadTimeout(f"Bearer {ACCESS_TOKEN}"),
        ],
        ids=["connection error", "connect timeout", "read timeout"],
    )
    def test_no_answer_leaves_the_row_pending_for_the_retry(
        self, ads_store, post, error
    ):
        order = ads_order()
        post.side_effect = error

        with pytest.raises(GoogleAdsDmTransientError) as raised:
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.PENDING
        assert row.http_status is None
        for text in (row.error_message, str(raised.value)):
            assert ACCESS_TOKEN not in text
        assert raised.value.__cause__ is None
        assert raised.value.__suppress_context__

    def test_the_retry_sends_and_flips_the_row_to_sent(self, ads_store, post):
        order = ads_order()
        paid_at = micros_ago(minutes=1)
        post.side_effect = requests.ConnectionError("down")
        with pytest.raises(GoogleAdsDmTransientError):
            dispatch_purchase_event.run(order.pk, paid_at)
        post.side_effect = None
        post.return_value = answer(200, {})

        dispatch_purchase_event.run(order.pk, paid_at)

        assert post.call_count == 2
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.SENT
        assert row.error_message == ""

    def test_the_last_attempt_ends_the_row_failed(self, db, credentials, post):
        # Applied as a worker applies it, in a real store: only then does the
        # task carry the retry count it reads.
        store = store_tenant(
            "google_ads_store",
            google_ads_customer_id=CUSTOMER_ID,
            google_ads_purchase_conversion_action_id=ACTION_ID,
        )
        set_switch(True)
        order = ads_order()
        post.side_effect = requests.Timeout("slow")

        with pytest.raises(GoogleAdsDmTransientError):
            dispatch_purchase_event.apply(
                (order.pk, micros_ago(minutes=1)),
                retries=dispatch_purchase_event.max_retries,
                headers={"_schema_name": store.schema_name},
                throw=True,
            )

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == (
            "No answer from the Data Manager API (Timeout)"
        )


class TestARunOutSend:
    """A send that fails for good records itself ``FAILED``
    (``core.order_event_log.OrderEventSenderTask``)."""

    def test_a_final_database_failure_queues_mark_failed_in_its_store(
        self, db, credentials
    ):
        store = store_tenant(
            "google_ads_db_fail_store",
            google_ads_customer_id=CUSTOMER_ID,
            google_ads_purchase_conversion_action_id=ACTION_ID,
        )
        set_switch(True)
        order = ads_order()

        with (
            patch(
                "google_ads_dm.tasks._send_once",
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
        queue.assert_called_once_with(
            kwargs={
                "model_label": "google_ads_dm.GoogleAdsDmEventLog",
                "order_id": order.pk,
                "error_message": "connection refused",
            },
            headers={"_schema_name": store.schema_name},
        )

    def test_a_final_database_failure_ends_the_pending_row_failed(
        self, db, credentials
    ):
        store = store_tenant(
            "google_ads_db_fail_e2e",
            google_ads_customer_id=CUSTOMER_ID,
            google_ads_purchase_conversion_action_id=ACTION_ID,
        )
        set_switch(True)
        order = ads_order()
        row = GoogleAdsDmEventLog.objects.create(
            order=order, status=EventStatus.PENDING
        )

        with patch(
            "google_ads_dm.tasks._send_once",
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


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("retries", "state"),
    [(0, "RETRY"), (dispatch_purchase_event.max_retries, "FAILURE")],
    ids=["retries left", "retries run out"],
)
def test_a_copy_that_never_held_the_lock_leaves_the_row_to_the_holder(
    credentials, post, retries, state
):
    store = store_tenant(
        "google_ads_locked_store",
        google_ads_customer_id=CUSTOMER_ID,
        google_ads_purchase_conversion_action_id=ACTION_ID,
    )
    set_switch(True)
    order = ads_order()
    row, _ = GoogleAdsDmEventLog.objects.get_or_create(order=order)

    with (
        patch.object(dispatch_purchase_event, "apply_async"),
        patch(
            "core.order_event_log.mark_order_event_log_failed.apply_async"
        ) as mark_failed,
        lock_held_elsewhere(
            f"google_ads_dm.order:{store.schema_name}:{order.pk}"
        ),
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


class TestARetryableAnswerIsRetried:
    """Google's "Understand API errors" page lists what to retry."""

    @pytest.mark.parametrize("status", [408, 500, 502, 503, 504])
    def test_a_transient_status_leaves_the_row_pending_for_the_retry(
        self, ads_store, post, status
    ):
        order = ads_order()
        post.return_value = answer(status)

        with pytest.raises(GoogleAdsDmTransientError):
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.PENDING
        assert row.http_status is None
        assert row.error_message == (
            f"The Data Manager API answered HTTP {status}, to retry"
        )

    @pytest.mark.parametrize(
        ("status", "grpc_status"),
        [
            (503, "UNAVAILABLE"),
            (500, "INTERNAL"),
            (504, "DEADLINE_EXCEEDED"),
            (500, "UNKNOWN"),
            (409, "ABORTED"),
        ],
    )
    def test_each_retryable_grpc_status_is_retried(
        self, ads_store, post, status, grpc_status
    ):
        post.return_value = answer(status, google_error(status, grpc_status))

        with pytest.raises(GoogleAdsDmTransientError):
            dispatch_purchase_event.run(ads_order().pk, micros_ago(minutes=1))

    def test_a_conflict_that_is_not_aborted_is_a_refusal(self, ads_store, post):
        order = ads_order()
        post.return_value = answer(409, google_error(409, "ALREADY_EXISTS"))

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.http_status == 409

    def test_the_per_minute_rate_limit_is_retried(self, ads_store, post):
        order = ads_order()
        post.return_value = answer(
            429,
            google_error(
                429,
                "RESOURCE_EXHAUSTED",
                quota_info("IngestionMutateRequestsPerMinutePerProject"),
            ),
        )

        with pytest.raises(GoogleAdsDmTransientError):
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert (
            GoogleAdsDmEventLog.objects.get(order=order).status
            == EventStatus.PENDING
        )

    def test_a_rate_limit_that_names_no_quota_is_retried(self, ads_store, post):
        post.return_value = answer(429)

        with pytest.raises(GoogleAdsDmTransientError):
            dispatch_purchase_event.run(ads_order().pk, micros_ago(minutes=1))

    def test_the_daily_quota_is_not_retried(self, ads_store, post):
        order = ads_order()
        post.return_value = answer(
            429,
            google_error(
                429,
                "RESOURCE_EXHAUSTED",
                quota_info("IngestionMutateRequestsPerDayPerProject"),
            ),
        )

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.http_status == 429

    def test_an_earlier_attempt_carries_the_answer_and_leaves_the_row(
        self, ads_store, post
    ):
        order = ads_order()
        body = google_error(503, "UNAVAILABLE")
        post.return_value = answer(503, body)

        with pytest.raises(GoogleAdsDmTransientError) as raised:
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert raised.value.answer == client.IngestAnswer(status=503, body=body)
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.PENDING
        assert row.http_status is None
        assert row.error_message == (
            "The Data Manager API answered HTTP 503, to retry"
        )

    def test_the_error_keeps_its_answer_through_pickling(self):
        # As Celery sends it from the pool process to the worker.
        error = GoogleAdsDmTransientError(
            "answered HTTP 503",
            answer=client.IngestAnswer(status=503, body={"error": {}}),
        )

        copy = pickle.loads(pickle.dumps(error))

        assert str(copy) == "answered HTTP 503"
        assert copy.answer == error.answer

    def test_the_retry_that_runs_out_ends_failed_with_the_reason(
        self, db, credentials, post
    ):
        store = store_tenant(
            "google_ads_store",
            google_ads_customer_id=CUSTOMER_ID,
            google_ads_purchase_conversion_action_id=ACTION_ID,
        )
        set_switch(True)
        order = ads_order()
        post.return_value = answer(503, google_error(503, "UNAVAILABLE"))

        with pytest.raises(GoogleAdsDmTransientError):
            dispatch_purchase_event.apply(
                (order.pk, micros_ago(minutes=1)),
                retries=dispatch_purchase_event.max_retries,
                headers={"_schema_name": store.schema_name},
                throw=True,
            )

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.http_status == 503
        assert row.error_message == (
            "The Data Manager API answered HTTP 503, to retry: "
            "Google's message."
        )


@contextmanager
def stored_after_each_save():
    """What the database holds of the row after each ``save`` of it."""
    stored = []
    save = GoogleAdsDmEventLog.save

    def recording_save(row, *args, **kwargs):
        save(row, *args, **kwargs)
        stored.append(
            GoogleAdsDmEventLog.objects.values(
                "status", "http_status", "request_id", "error_message"
            ).get(pk=row.pk)
        )

    with patch.object(GoogleAdsDmEventLog, "save", recording_save):
        yield stored


class TestOneSavePerOutcome:
    """Google's answer is stored by the save that stores the status, so a
    database failure cannot leave an ended row without it."""

    @pytest.mark.parametrize(
        ("response", "stored_row"),
        [
            (
                answer(200, {"requestId": "req-1"}),
                {
                    "status": EventStatus.SENT,
                    "http_status": 200,
                    "request_id": "req-1",
                    "error_message": "",
                },
            ),
            (
                answer(400, google_error(400, "INVALID_ARGUMENT")),
                {
                    "status": EventStatus.FAILED,
                    "http_status": 400,
                    "request_id": "",
                    "error_message": (
                        "Google Ads answered HTTP 400: Google's message."
                    ),
                },
            ),
        ],
        ids=["accepted", "refused"],
    )
    def test_an_answer_that_ends_the_task(
        self, ads_store, post, response, stored_row
    ):
        order = ads_order()
        GoogleAdsDmEventLog.objects.create(order=order)
        post.return_value = response

        with stored_after_each_save() as stored:
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert stored == [stored_row]

    def test_a_retryable_answer_on_the_last_attempt(
        self, db, credentials, post
    ):
        store = store_tenant(
            "google_ads_one_save",
            google_ads_customer_id=CUSTOMER_ID,
            google_ads_purchase_conversion_action_id=ACTION_ID,
        )
        set_switch(True)
        order = ads_order()
        GoogleAdsDmEventLog.objects.create(order=order)
        post.return_value = answer(503, google_error(503, "UNAVAILABLE"))

        with (
            stored_after_each_save() as stored,
            pytest.raises(GoogleAdsDmTransientError),
        ):
            dispatch_purchase_event.apply(
                (order.pk, micros_ago(minutes=1)),
                retries=dispatch_purchase_event.max_retries,
                headers={"_schema_name": store.schema_name},
                throw=True,
            )

        assert stored == [
            {
                "status": EventStatus.FAILED,
                "http_status": 503,
                "request_id": "",
                "error_message": (
                    "The Data Manager API answered HTTP 503, to retry: "
                    "Google's message."
                ),
            }
        ]


class TestGoogleAnswerIsKept:
    """The row keeps Google's own words, never a value of the order."""

    def test_the_request_id_of_an_accepted_request_is_stored(
        self, ads_store, post
    ):
        order = ads_order()
        post.return_value = answer(200, {"requestId": "req-123"})

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.SENT
        assert row.request_id == "req-123"
        assert row.error_message == ""

    def test_an_answer_without_json_is_sent_with_no_request_id(
        self, ads_store, post
    ):
        order = ads_order()
        post.return_value = answer(200)

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.SENT
        assert row.request_id == ""

    def test_a_refusal_keeps_the_message_and_each_violated_field(
        self, ads_store, post
    ):
        order = ads_order()
        post.return_value = answer(
            400,
            google_error(
                400,
                "INVALID_ARGUMENT",
                {
                    "@type": "type.googleapis.com/google.rpc.BadRequest",
                    "fieldViolations": [
                        {
                            "field": "destinations[0].login_account.account_id",
                            "description": "String is not a valid number.",
                            "reason": "INVALID_NUMBER_FORMAT",
                        },
                        {
                            "field": "events[0].currency",
                            "description": "Unknown currency.",
                        },
                    ],
                },
            ),
        )

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.http_status == 400
        assert row.request_id == ""
        assert row.error_message == (
            "Google Ads answered HTTP 400: Google's message.; "
            "destinations[0].login_account.account_id: "
            "String is not a valid number.; "
            "events[0].currency: Unknown currency."
        )

    def test_a_refusal_with_no_body_keeps_the_status_message(
        self, ads_store, post
    ):
        order = ads_order()
        post.return_value = answer(403)

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert GoogleAdsDmEventLog.objects.get(order=order).error_message == (
            "Google Ads answered HTTP 403"
        )

    def test_a_long_message_is_cut(self, ads_store, post):
        order = ads_order()
        body = google_error(400, "INVALID_ARGUMENT")
        body["error"]["message"] = "x" * 5000
        post.return_value = answer(400, body)

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert len(row.error_message) == 2000
        assert row.error_message.startswith("Google Ads answered HTTP 400: x")

    def test_a_field_warning_is_logged_at_warning_and_the_row_is_sent(
        self, ads_store, post, caplog
    ):
        order = ads_order()
        post.return_value = answer(
            200,
            {
                "requestId": "req-9",
                "fieldWarnings": [
                    {
                        "field": "events[0].user_data.user_identifiers[0]",
                        "description": "Email could not be matched.",
                        "reason": "INVALID_VALUE",
                    }
                ],
            },
        )

        with caplog.at_level(logging.WARNING, logger="google_ads_dm.tasks"):
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert GoogleAdsDmEventLog.objects.get(order=order).status == (
            EventStatus.SENT
        )
        (record,) = [
            r
            for r in caplog.records
            if r.name == "google_ads_dm.tasks" and r.levelno == logging.WARNING
        ]
        assert record.getMessage() == (
            "google_ads_dm: Google did not accept "
            "events[0].user_data.user_identifiers[0] of order "
            f"{order.pk}'s purchase: Email could not be matched."
        )

    def test_send_returns_the_status_and_the_body(self, ads_store, post):
        post.return_value = answer(200, {"requestId": "r"})

        result = client.send({"events": []}, validate_only=True)

        assert result == client.IngestAnswer(
            status=200, body={"requestId": "r"}
        )


class TestAnAnswerEndsTheTask:
    @pytest.mark.parametrize("status", [400, 403, 404])
    def test_a_refusal_is_logged_failed_and_not_retried(
        self, ads_store, post, status
    ):
        order = ads_order()
        post.return_value = answer(status)

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.http_status == status
        assert row.error_message == f"Google Ads answered HTTP {status}"

    def test_a_failed_order_is_not_sent_again(self, ads_store, post):
        order = ads_order()
        post.return_value = answer(400)
        dispatch_purchase_event.run(order.pk, micros_ago(minutes=2))

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_called_once()

    def test_a_request_that_cannot_be_made_is_failed_without_a_retry(
        self, ads_store, post
    ):
        order = ads_order()
        post.side_effect = requests.exceptions.InvalidURL(f"bad {ACCESS_TOKEN}")

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert ACCESS_TOKEN not in row.error_message
