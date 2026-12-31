import json
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from allauth.account.models import EmailAddress
from allauth.account.signals import (
    email_changed,
    password_changed,
    password_reset,
)
from celery.exceptions import Retry
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_tenants.utils import tenant_context
from py_vapid.utils import b64urldecode
from redis.exceptions import ConnectionError as RedisConnectionError

from notification import web_push
from notification.enum import WEB_PUSH_TYPES
from notification.enum import NotificationTypeEnum as Event
from notification.models import (
    Notification,
    NotificationUser,
    PushSubscription,
)
from notification.services import create_user_notification
from notification.tasks import send_notification_task, send_web_push
from tenant.models import TenantDomain
from tests.utils.model_fields import model_field
from tests.utils.push import ENDPOINT, Browser, push_service
from tests.utils.staff import store_tenant
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory
from user.models import UserAccount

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
        patch("django.utils.timezone.now", return_value=row.created_at),
        push_service(answer) as sent,
        patch.object(send_web_push, "retry", side_effect=Retry()) as again,
    ):
        if retried:
            with pytest.raises(Retry):
                send_web_push.run(str(row.uuid), device.pk)
            again.assert_called_once()
            assert ENDPOINT not in str(again.call_args)
            assert again.call_args.kwargs["countdown"] == {
                429: 50,
                "unreadable_wait": 60,
            }.get(status, 10)
        else:
            send_web_push.run(str(row.uuid), device.pk)
            again.assert_not_called()

    [(request, options)] = sent
    assert (request.method, request.url) == ("POST", ENDPOINT)
    assert options["timeout"] == (1.5, 4)
    assert request.headers["TTL"] == "300"
    assert request.headers["Urgency"] == "low"
    token = request.headers["Authorization"].split("t=")[1].split(",")[0]
    claims = json.loads(b64urldecode(token.split(".")[1].encode()))
    lifetime = claims["exp"] - time.time()
    assert 12 * 60 * 60 - 60 < lifetime <= 12 * 60 * 60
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
            f"Push refused store=webpush service=fcm.googleapis.com status={status}"
        ]
    for secret in [ENDPOINT, device.auth, device.p256dh]:
        assert secret not in caplog.text


@pytest.mark.parametrize(
    ("status", "asked", "attempt", "age", "wait"),
    [
        # Without a wait named: 60 s after a 429, 10 s otherwise, doubling.
        (429, None, 0, 0, 60),
        (429, None, 2, 0, 240),
        (503, None, 0, 0, 10),
        (503, None, 2, 0, 40),
        (429, "soon", 0, 0, 60),
        # A named one is honoured in full, never cut short.
        (429, "3600", 0, 0, 3600),
        (503, "1", 0, 0, 10),
        # Past the notice's lifetime there is no other try.
        (429, "86401", 0, 0, None),
        (429, "3600", 0, 86000, None),
        (503, None, 0, 86000, 10),
    ],
)
def test_the_wait_before_another_try(
    delivery, settings, status, asked, attempt, age, wait
):
    _, device, row = delivery
    settings.PUSH_TTL_SECONDS = 86400
    NotificationUser.objects.filter(pk=row.pk).update(
        created_at=timezone.now() - timedelta(seconds=age)
    )
    headers = {} if asked is None else {"Retry-After": asked}

    with push_service(lambda request: (status, headers)):
        again = web_push.deliver(str(row.uuid), device.pk, attempt=attempt)

    assert again == (None if wait is None else (status, wait))


@pytest.mark.parametrize(
    ("age", "ttl"),
    [
        (0, "300"),
        (100, "200"),
        (299.5, "1"),
        (300, None),
        (5 * 24 * 60 * 60, None),
    ],
)
@pytest.mark.parametrize("attempt", [0, 2], ids=["first_try", "a_retry"])
def test_a_push_service_is_given_what_is_left_of_a_notices_life(
    delivery, settings, attempt, age, ttl
):
    """A task can wait in the queue, or for a database, a broker or a
    connection to come back, longer than the notice lives."""
    _, device, row = delivery
    settings.PUSH_TTL_SECONDS = 300
    sent_at = row.created_at + timedelta(seconds=age)

    with (
        patch("django.utils.timezone.now", return_value=sent_at),
        push_service(accepted) as sent,
    ):
        assert web_push.deliver(str(row.uuid), device.pk, attempt) is None

    assert [request.headers["TTL"] for request, _ in sent] == (
        [] if ttl is None else [ttl]
    )


def test_each_try_doubles_the_wait(delivery):
    _, device, row = delivery
    send_web_push.push_request(retries=2)
    try:
        with (
            push_service(lambda request: (503, {})),
            patch.object(send_web_push, "retry", side_effect=Retry()) as again,
            pytest.raises(Retry),
        ):
            send_web_push.run(str(row.uuid), device.pk)
    finally:
        send_web_push.pop_request()

    assert again.call_args.kwargs["countdown"] == 40
    assert str(again.call_args.kwargs["exc"]) == "Push service status 503"


@pytest.mark.parametrize("error", [OperationalError, RedisConnectionError])
def test_a_store_that_cannot_be_read_is_tried_again(delivery, error):
    _, device, row = delivery
    with (
        patch.object(web_push, "deliver", side_effect=error()),
        patch.object(send_web_push, "retry", side_effect=Retry()) as again,
        pytest.raises(Retry),
    ):
        send_web_push.run(str(row.uuid), device.pk)

    assert again.call_args.kwargs["countdown"] == 10


def test_the_task_ends_a_service_that_trickles_its_answer(settings):
    soft, hard = send_web_push.soft_time_limit, send_web_push.time_limit
    assert (soft, hard) == (
        settings.PUSH_TASK_SOFT_TIME_LIMIT,
        settings.PUSH_TASK_TIME_LIMIT,
    )
    assert sum(settings.PUSH_TIMEOUT) < soft < hard


@pytest.mark.parametrize(
    "failure", ["refused", "request_failed"], ids=["answer", "no_answer"]
)
def test_a_log_names_the_service_not_the_host_a_customer_chose(
    store, caplog, failure
):
    user = UserAccountFactory()
    device = Browser().register(
        user, endpoint="https://customer-chosen.push.apple.com/a"
    )
    with patch.object(send_web_push, "apply_async"):
        row = notify(user)

    def answer(request):
        if failure == "request_failed":
            raise requests.exceptions.InvalidURL(request.url)
        return 413, {}

    with push_service(answer):
        send_web_push.run(str(row.uuid), device.pk)

    assert [
        r.message for r in caplog.records if r.name == "notification.web_push"
    ] == [
        "Push request failed store=webpush service=.push.apple.com"
        if failure == "request_failed"
        else "Push refused store=webpush service=.push.apple.com status=413"
    ]


def _password_changed(user):
    password_changed.send(sender=UserAccount, request=None, user=user)


def _password_reset(user):
    password_reset.send(sender=UserAccount, request=None, user=user)


def _email_changed(user):
    email_changed.send(
        sender=EmailAddress,
        request=None,
        user=user,
        from_email_address="old@example.com",
        to_email_address="new@example.com",
    )


def _deactivated_and_back(user):
    user.is_active = False
    user.save()
    UserAccount.objects.filter(pk=user.pk).update(is_active=True)


@pytest.mark.parametrize(
    "ending",
    [_password_changed, _password_reset, _email_changed, _deactivated_and_back],
)
def test_ending_the_logins_ends_the_push_devices(delivery, ending):
    _, device, row = delivery
    theirs = Browser().register(UserAccountFactory(), endpoint=ENDPOINT + "b")

    ending(row.user)

    assert list(PushSubscription.objects.all()) == [theirs]
    with push_service(accepted) as sent:
        send_web_push.run(str(row.uuid), device.pk)
    assert sent == []


@pytest.mark.parametrize(
    ("event", "title"),
    [
        (
            Event.BOXNOW_PARCEL_AT_LOCKER,
            "Your parcel is ready for collection at the locker.",
        ),
        (Event.BOXNOW_PARCEL_DELIVERED, "Your parcel has been collected."),
        (Event.ACS_OUT_FOR_DELIVERY, "Your parcel is out for delivery."),
    ],
)
def test_a_carrier_notice_has_a_title_of_its_own(store, event, title):
    user = UserAccountFactory()
    browser = Browser()
    device = browser.register(user)
    with patch.object(send_web_push, "apply_async"):
        row = notify(user, event)

    with push_service(accepted) as sent:
        send_web_push.run(str(row.uuid), device.pk)

    [(request, _)] = sent
    assert (
        json.loads(browser.decrypt(request))["notification"]["title"] == title
    )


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
    "change",
    [
        "off",
        "host",
        "gone",
        "account",
        "different_owner",
        "no_keys",
        "suspended",
        "deactivated",
        "other_event",
    ],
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
    elif change == "suspended":
        type(store).objects.filter(pk=store.pk).update(is_active=False)
        store.refresh_from_db()
    elif change == "deactivated":
        # Around the save, whose receiver removes the device.
        UserAccount.objects.filter(pk=row.user_id).update(is_active=False)
    elif change == "other_event":
        Notification.objects.filter(pk=row.notification_id).update(
            notification_type=Event.PRICE_DROP_FAVOURITE
        )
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
    title_field = model_field(Notification.translations.field.model, "title")
    link_field = model_field(Notification, "link")
    assert title_field.max_length
    assert link_field.max_length
    # Four bytes a character in UTF-8.
    title = "\U0001d11e" * title_field.max_length
    notice = row.notification
    Notification.objects.filter(pk=notice.pk).update(
        notification_type=Event.ORDER_CREATED,
        link="/" + "a" * (link_field.max_length - 1),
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


def test_a_store_without_a_key_pair_says_so_once_for_a_notice(store, caplog):
    user = UserAccountFactory()
    for suffix in ("1", "2"):
        Browser().register(user, endpoint=ENDPOINT + suffix)
    type(store).objects.filter(pk=store.pk).update(
        vapid_private_key="", vapid_public_key=""
    )
    store.refresh_from_db()

    with patch.object(send_web_push, "apply_async") as publish:
        notify(user)

    publish.assert_not_called()
    assert [
        (r.levelname, r.message)
        for r in caplog.records
        if r.name.startswith("notification")
    ] == [("ERROR", "Push without a key pair store=webpush")]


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


def test_the_last_attempt_names_the_services_status(delivery, store):
    _, device, row = delivery
    with (
        push_service(lambda request: (429, {"Retry-After": "17"})),
        pytest.raises(requests.HTTPError, match="^Push service status 429$"),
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
