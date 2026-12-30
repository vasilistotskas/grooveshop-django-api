import json
from unittest.mock import patch

import pytest
import requests
from celery.exceptions import Retry
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django_tenants.utils import tenant_context

from notification.enum import WEB_PUSH_TYPES
from notification.enum import NotificationTypeEnum as Event
from notification.models import Notification, PushSubscription
from notification.services import create_user_notification
from notification.tasks import send_notification_task, send_web_push
from tenant.models import TenantDomain
from tests.utils.push import ENDPOINT, Browser, push_service
from tests.utils.staff import store_tenant
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def test_every_event_has_a_decision():
    sent = {
        "order_created",
        "order_processing",
        "order_shipped",
        "order_delivered",
        "order_completed",
        "order_canceled",
        "order_refunded",
        "shipment_dispatched",
        "payment_confirmed",
        "payment_failed",
        "restock_favourite",
        "BOXNOW_PARCEL_AT_LOCKER",
        "BOXNOW_PARCEL_DELIVERED",
        "ACS_OUT_FOR_DELIVERY",
    }
    refused = {"price_drop_favourite", "loyalty_tier_up", "comment_liked"}
    assert set(Event.values) == sent | refused
    assert WEB_PUSH_TYPES == sent


def notify(user, event=Event.ORDER_CREATED):
    row = create_user_notification(
        user,
        notification_type=event,
        translations={
            "en": {"title": "Order placed", "message": "Alex, €123"},
            "el": {"title": "Νέα παραγγελία", "message": "Αθήνα 42"},
        },
        link="/account/orders/42",
    )
    assert row
    return row


@pytest.fixture
def store():
    tenant = store_tenant("webpush", available_locales=["el", "en"])
    TenantDomain.objects.create(
        tenant=tenant, domain="store.example", is_primary=True
    )
    with (
        tenant_context(tenant),
        patch.object(send_notification_task, "apply_async"),
    ):
        switch_store_settings(WEB_PUSH_ENABLED=True)
        yield tenant


@pytest.fixture
def delivery(store):
    user = UserAccountFactory()
    browser = Browser()
    device = browser.register(user)
    with patch.object(send_web_push, "apply_async") as publish:
        row = notify(user, Event.BOXNOW_PARCEL_AT_LOCKER)
    publish.assert_called_once()
    assert (
        publish.call_args.kwargs["headers"]["_schema_name"] == store.schema_name
    )
    assert publish.call_args.kwargs["args"] == [str(row.uuid), device.pk]
    return browser, device, row


def accepted(request):
    return 201, {}


@pytest.mark.parametrize(
    "status",
    [201, 302, 404, 410, 413, 429, "unreadable_wait", 500, "timeout"],
)
def test_service_answer(delivery, status, settings, caplog):
    browser, device, row = delivery
    settings.PUSH_TIMEOUT = (1.5, 4)
    settings.PUSH_TTL_SECONDS = 300
    settings.PUSH_URGENCY = "low"
    settings.PUSH_RETRY_AFTER_MAX_SECONDS = 45

    def answer(request):
        match status:
            case "timeout":
                raise requests.ConnectTimeout(request.url)
            case "unreadable_wait":
                return 429, {"Retry-After": "soon"}
            case 429:
                return 429, {"Retry-After": "50"}
            case 302:
                return 302, {"Location": "https://elsewhere.example/a"}
        return status, {}

    retried = status in (429, "unreadable_wait", 500, "timeout")
    with (
        push_service(answer) as sent,
        patch.object(send_web_push, "retry", side_effect=Retry()) as again,
    ):
        if retried:
            with pytest.raises(Retry):
                send_web_push.run(str(row.uuid), device.pk)
            again.assert_called_once()
            assert ENDPOINT not in str(again.call_args)
            if status == 429:
                assert again.call_args.kwargs["countdown"] == 45
        else:
            send_web_push.run(str(row.uuid), device.pk)
            again.assert_not_called()

    [(request, options)] = sent
    assert (request.method, request.url) == ("POST", ENDPOINT)
    assert options["timeout"] == (1.5, 4)
    assert request.headers["TTL"] == "300"
    assert request.headers["Urgency"] == "low"
    assert json.loads(browser.decrypt(request)) == {
        "web_push": 8030,
        "notification": {
            "title": "Your parcel is ready for collection at the locker.",
            "body": "",
            "lang": "en",
            "tag": str(row.notification_id),
            "navigate": "https://store.example/en/account/orders/42",
        },
    }
    if status in (404, 410):
        assert not PushSubscription.objects.exists()
    else:
        device.refresh_from_db()
        assert (device.last_delivered is not None) == (status == 201)
    if status in (302, 413):
        assert [
            r.message
            for r in caplog.records
            if r.name == "notification.web_push"
        ] == [
            f"Push refused store=webpush host=fcm.googleapis.com status={status}"
        ]
    for secret in [ENDPOINT, device.auth, device.p256dh]:
        assert secret not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_no_transaction_waits_on_the_push_service(delivery):
    """The database ends a session idle in a transaction before the
    service's timeouts run out."""
    _, device, row = delivery
    open_transaction = []

    def answer(request):
        open_transaction.append(connection.in_atomic_block)
        return 201, {}

    with push_service(answer):
        send_web_push.run(str(row.uuid), device.pk)

    assert open_transaction == [False]


@pytest.mark.parametrize("status", [201, 410])
def test_an_answer_never_touches_a_device_that_changed_hands(delivery, status):
    _, device, row = delivery
    other = UserAccountFactory()

    def answer(request):
        Browser().register(other)
        return status, {}

    with push_service(answer):
        send_web_push.run(str(row.uuid), device.pk)

    moved = PushSubscription.objects.get()
    assert (moved.account, moved.last_delivered) == (other, None)


@pytest.mark.parametrize(
    "change", ["off", "host", "gone", "account", "different_owner", "no_keys"]
)
def test_a_queued_notice_is_checked_again(delivery, store, settings, change):
    browser, device, row = delivery
    device_id = device.pk
    if change == "off":
        switch_store_settings(WEB_PUSH_ENABLED=False)
    elif change == "host":
        settings.PUSH_SERVICE_HOSTS = ("different.example",)
    elif change == "gone":
        device.delete()
    elif change == "account":
        row.user.delete()
    elif change == "no_keys":
        # What a staging refresh leaves.
        type(store).objects.filter(pk=store.pk).update(
            vapid_private_key="", vapid_public_key=""
        )
        store.refresh_from_db()
    else:
        device_id = browser.register(UserAccountFactory()).pk
    with push_service(accepted) as sent:
        send_web_push.run(str(row.uuid), device_id)
    assert sent == []


def test_a_store_without_a_domain_sends_nothing(delivery, store, caplog):
    _, device, row = delivery
    TenantDomain.objects.filter(tenant=store).delete()
    with push_service(accepted) as sent:
        send_web_push.run(str(row.uuid), device.pk)
    assert sent == []
    assert [
        r.message for r in caplog.records if r.name == "notification.web_push"
    ] == ["Push without a domain store=webpush"]


def test_the_longest_notice_fits_every_push_service(delivery):
    browser, device, row = delivery
    fields = Notification._meta.get_field
    translated = Notification.translations.field.model._meta.get_field
    # Four bytes a character in UTF-8.
    title = "\U0001d11e" * translated("title").max_length
    notice = row.notification
    Notification.objects.filter(pk=notice.pk).update(
        notification_type=Event.ORDER_CREATED,
        link="/" + "a" * (fields("link").max_length - 1),
    )
    notice.translations.filter(language_code="en").update(title=title)

    with push_service(accepted) as sent:
        send_web_push.run(str(row.uuid), device.pk)

    [(request, _)] = sent
    assert (
        json.loads(browser.decrypt(request))["notification"]["title"] == title
    )


def test_greek_title_and_repeat_tag(store):
    user = UserAccountFactory()
    browser = Browser()
    device = browser.register(user, "el")
    with patch.object(send_web_push, "apply_async"):
        row = notify(user)
    with push_service(accepted) as sent:
        for _ in range(2):
            send_web_push.run(str(row.uuid), device.pk)
    assert len(sent) == 2
    for request, _ in sent:
        raw = browser.decrypt(request)
        assert "Νέα παραγγελία".encode() in raw
        assert json.loads(raw) == {
            "web_push": 8030,
            "notification": {
                "title": "Νέα παραγγελία",
                "body": "",
                "lang": "el",
                "tag": str(row.notification_id),
                "navigate": "https://store.example/account/orders/42",
            },
        }


def test_one_query_without_devices_and_one_task_per_device(store):
    user = UserAccountFactory()
    with patch.object(send_web_push, "apply_async") as publish:
        with CaptureQueriesContext(connection) as skipped:
            notify(user, Event.PRICE_DROP_FAVOURITE)
        with CaptureQueriesContext(connection) as empty:
            notify(user)
        assert len(empty) == len(skipped) + 1
        assert any(
            "notification_pushsubscription" in query["sql"] for query in empty
        )
        devices = [
            Browser().register(user, endpoint=ENDPOINT + suffix)
            for suffix in ("1", "2")
        ]
        notify(user, Event.PRICE_DROP_FAVOURITE)
        switch_store_settings(WEB_PUSH_ENABLED=False)
        notify(user)
        publish.assert_not_called()
        switch_store_settings(WEB_PUSH_ENABLED=True)
        row = notify(user)
        assert sorted(c.kwargs["args"] for c in publish.call_args_list) == [
            [str(row.uuid), device.pk] for device in devices
        ]


@pytest.mark.django_db(transaction=True)
def test_rollback_cancels_the_push(store):
    user = UserAccountFactory()
    Browser().register(user)
    with patch.object(send_web_push, "apply_async") as publish:
        with transaction.atomic():
            notify(user)
            transaction.set_rollback(True)
        publish.assert_not_called()
        notify(user)
        publish.assert_called_once()


def last_attempt(store, row, device):
    send_web_push.apply(
        args=[str(row.uuid), device.pk],
        headers={"_schema_name": store.schema_name},
        retries=send_web_push.max_retries,
        throw=True,
    )


def test_last_connection_failure_has_no_device_address(delivery, store):
    _, device, row = delivery

    def answer(request):
        raise requests.ReadTimeout(request.url)

    with (
        push_service(answer),
        pytest.raises(
            requests.ConnectionError, match="^Push service unavailable$"
        ),
    ):
        last_attempt(store, row, device)


def test_last_attempt_says_the_service_asked_to_wait(delivery, store):
    _, device, row = delivery
    with (
        push_service(lambda request: (429, {"Retry-After": "17"})),
        pytest.raises(requests.HTTPError, match="^Push service asked to wait$"),
    ):
        last_attempt(store, row, device)


def test_service_can_ask_for_a_shorter_wait(delivery):
    _, device, row = delivery
    with (
        push_service(lambda request: (503, {"Retry-After": "17"})),
        patch.object(send_web_push, "retry", side_effect=Retry()) as again,
        pytest.raises(Retry),
    ):
        send_web_push.run(str(row.uuid), device.pk)
    assert again.call_args.kwargs["countdown"] == 17


def test_no_store_no_send(delivery):
    _, device, row = delivery
    with push_service(accepted) as sent:
        send_web_push.apply(
            args=[str(row.uuid), device.pk],
            headers={"_schema_name": "missing_push_store"},
            throw=True,
        )
    assert sent == []
