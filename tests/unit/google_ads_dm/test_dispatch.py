"""When ``google_ads_dm`` sends and skips.

Covers ``src/google_ads_dm/tasks.py``, ``client.py`` and ``signals.py`` up to
the request: each reason a paid order sends nothing, the request made, the
access token and the projected token never in an error, and one send per
order however often the task runs. That no token reaches a log, through
google-auth's real token exchange, is in ``test_keyless_credentials.py``. What a send leaves behind (retries, a run-out
send, Google's answer) is in ``test_send_outcomes.py``. Mocked: the HTTP call
under ``AuthorizedSession`` (``requests.Session.request``, the ``post``
fixture) and the Google credentials; the scheduling tests also stub
``tenant_celery.dispatch_on_commit``.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from google.auth import exceptions as google_auth_exceptions

from core.order_event_log import EventStatus
from google_ads_dm import client
from google_ads_dm.exceptions import GoogleAdsDmTransientError
from google_ads_dm.models import GoogleAdsDmEventLog, GoogleAdsDmSkipReason
from google_ads_dm.tasks import dispatch_purchase_event
from order.enum.status import PaymentStatus
from order.models.history import OrderHistory
from order.signals import order_created, order_paid
from pay_way.enum.settlement import PaySettlement
from tests.unit.google_ads_dm.conftest import (
    ACCESS_TOKEN,
    ACTION_ID,
    CUSTOMER_ID,
    GCLID,
    ads_context,
    ads_order,
    answer,
    micros_ago,
    set_switch,
    store_stand_in,
)
from tests.utils.google_ads import SUBJECT_TOKEN
from tests.utils.orders import pay_way_for, switch_pay_way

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

    def test_a_platform_without_its_credential_configuration(
        self, bind_tenant, post, settings
    ):
        settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE = ""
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
        order = ads_order()
        order_pk = order.pk
        type(order)._base_manager.filter(pk=order_pk).delete()

        dispatch_purchase_event.run(order_pk, micros_ago(minutes=1))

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

        sent = post.call_args.kwargs["json"]
        expected = {
            **sent,
            "events": [
                {
                    key: value
                    for key, value in event.items()
                    if key not in ("adIdentifiers", "userData")
                }
                for event in sent["events"]
            ],
        }
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.payload == expected
        serialized = str(row.payload)
        assert GCLID not in serialized
        for identifier in sent["events"][0]["userData"]["userIdentifiers"]:
            for value in identifier.values():
                assert value not in serialized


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
        refreshed_token = "ya29.a0-refreshed-access-token"
        tokens = iter([ACCESS_TOKEN, refreshed_token])

        def issue_next(_request) -> None:
            credentials.token = next(tokens)
            credentials.expiry = None

        credentials.refresh_attempts.side_effect = issue_next
        post.side_effect = [answer(401), answer(200, {"requestId": "req-1"})]

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert post.call_count == 2
        assert credentials.refresh_attempts.call_count == 2
        assert (
            post.call_args_list[0].kwargs["headers"]["authorization"]
            == f"Bearer {ACCESS_TOKEN}"
        )
        assert (
            post.call_args_list[1].kwargs["headers"]["authorization"]
            == f"Bearer {refreshed_token}"
        )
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
            google_auth_exceptions.TransportError(
                f"down {ACCESS_TOKEN} {SUBJECT_TOKEN}"
            )
        )

        with pytest.raises(GoogleAdsDmTransientError) as raised:
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.PENDING
        for secret in (ACCESS_TOKEN, SUBJECT_TOKEN):
            assert secret not in row.error_message
            assert secret not in str(raised.value)
        assert raised.value.__cause__ is None
        assert raised.value.__suppress_context__

    def test_a_refused_token_request_fails_without_a_retry(
        self, ads_store, credentials, post
    ):
        order = ads_order()
        credentials.refresh_attempts.side_effect = (
            google_auth_exceptions.RefreshError(
                f"invalid_grant {SUBJECT_TOKEN}"
            )
        )

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == (
            "No access token for the platform's service account: Google "
            "refused the token request, or the pod has no projected token to "
            "exchange"
        )

    def test_a_token_refusal_google_auth_would_retry_is_retried(
        self, ads_store, credentials, post
    ):
        order = ads_order()
        # As ``client._TokenRequest`` raises it for a token call answered
        # with a status to retry.
        credentials.refresh_attempts.side_effect = (
            google_auth_exceptions.RefreshError(
                f"server_error {SUBJECT_TOKEN}", retryable=True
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

    def test_an_unusable_credential_configuration_fails_without_a_retry(
        self, bind_tenant, db, post, configuration_file
    ):
        configuration_file("not json")
        bind_tenant(store_stand_in())
        set_switch(True)
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        post.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == (
            "GOOGLE_DATA_MANAGER_CREDENTIALS_FILE is not an external_account "
            "credential configuration"
        )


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
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.SKIPPED
        assert row.skip_reason == GoogleAdsDmSkipReason.NO_CONTEXT

    def test_order_paid_queues_one_task_with_the_moment_it_was_paid(
        self, ads_store
    ):
        order = ads_order(pay_way=pay_way_for(PaySettlement.ONLINE))
        paid_at = _record_payment(order)

        with patch(
            "google_ads_dm.tasks.tenant_celery.dispatch_on_commit"
        ) as queue:
            order_paid.send(sender=type(order), order=order)

        # ``ga4_mp`` queues its own task on the same signal.
        ours = _our_tasks(queue)
        assert len(ours) == 1
        args = ours[0].args[1]
        assert args == [order.pk, _micros(paid_at)]
        assert ours[0].kwargs == {}

    def test_an_order_with_no_record_of_its_payment_is_not_queued(
        self, ads_store, caplog
    ):
        order = ads_order(pay_way=pay_way_for(PaySettlement.ONLINE))

        with patch(
            "google_ads_dm.tasks.tenant_celery.dispatch_on_commit"
        ) as queue:
            order_paid.send(sender=type(order), order=order)

        assert _our_tasks(queue) == []
        assert (
            f"google_ads_dm: order {order.pk} has no purchase time, its "
            "purchase is not sent"
        ) in caplog.messages

    def test_an_order_placed_offline_ignores_order_paid(self, ads_store):
        order = ads_order(pay_way=pay_way_for(PaySettlement.COURIER_CASH))

        with patch(
            "google_ads_dm.tasks.tenant_celery.dispatch_on_commit"
        ) as queue:
            order_paid.send(sender=type(order), order=order)

        assert _our_tasks(queue) == []

    @pytest.mark.parametrize(
        ("settlement", "queued"),
        [(PaySettlement.COURIER_CASH, True), (PaySettlement.ONLINE, False)],
        ids=["placed offline: sent when placed", "placed online: waits"],
    )
    def test_order_created_queues_only_an_order_placed_offline(
        self, ads_store, settlement, queued
    ):
        order = ads_order(pay_way=pay_way_for(settlement))

        with patch(
            "google_ads_dm.tasks.tenant_celery.dispatch_on_commit"
        ) as queue:
            order_created.send(sender=type(order), order=order)

        ours = _our_tasks(queue)
        if queued:
            assert len(ours) == 1
            assert len(ours[0].args) == 2
            assert ours[0].args[1] == [order.pk, _micros(order.created_at)]
            assert ours[0].kwargs == {}
        else:
            assert ours == []

    def test_an_order_switched_to_an_offline_pay_way_is_sent_when_paid(
        self, ads_store
    ):
        """Placed online (nothing sent when placed), moved by staff to bank
        transfer, then confirmed paid: neither event reported it before the
        order kept how it was placed."""
        order = ads_order(pay_way=pay_way_for(PaySettlement.ONLINE))

        with patch(
            "google_ads_dm.tasks.tenant_celery.dispatch_on_commit"
        ) as queue:
            order_created.send(sender=type(order), order=order)
            switch_pay_way(order, PaySettlement.OFFLINE_TRANSFER)
            _record_payment(order)
            order_paid.send(sender=type(order), order=order)

        assert [call.args[1][0] for call in _our_tasks(queue)] == [order.pk]

    def test_an_order_switched_to_an_online_pay_way_is_sent_once(
        self, ads_store
    ):
        """Placed offline (sent when placed), then moved to an online pay
        way and paid: the payment does not report it a second time."""
        order = ads_order(pay_way=pay_way_for(PaySettlement.COURIER_CASH))

        with patch(
            "google_ads_dm.tasks.tenant_celery.dispatch_on_commit"
        ) as queue:
            order_created.send(sender=type(order), order=order)
            switch_pay_way(order, PaySettlement.ONLINE)
            _record_payment(order)
            order_paid.send(sender=type(order), order=order)

        assert [call.args[1][0] for call in _our_tasks(queue)] == [order.pk]


def _record_payment(order):
    """What a settlement records, a minute ago; returns the moment."""
    paid_at = timezone.now() - timedelta(minutes=1)
    record = OrderHistory.log_payment_update(
        order=order,
        previous_value={"payment_status": PaymentStatus.PENDING},
        new_value={"payment_status": PaymentStatus.COMPLETED},
    )
    OrderHistory.objects.filter(pk=record.pk).update(created_at=paid_at)
    return paid_at


def _micros(moment):
    return int(moment.timestamp() * 1_000_000)


def _our_tasks(queue):
    """The calls that queue this app's task: ``ga4_mp`` queues its own on
    the same signals."""
    return [
        call
        for call in queue.call_args_list
        if call.args[0] is dispatch_purchase_event
    ]
