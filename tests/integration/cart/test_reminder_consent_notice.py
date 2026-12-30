"""A guest is told of their consent before any checkout reminder
(django#1215).

When the email leaves and who gets none, that it leaves once per consent
whatever runs beside it, that no reminder goes out without it, and what it
says.
"""

from __future__ import annotations

import re
import smtplib
import threading
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
import requests
from celery.exceptions import SoftTimeLimitExceeded
from django.core import mail
from django.core.exceptions import ValidationError
from django.db.models import F
from django.utils import timezone
from rest_framework.test import APIClient

from cart import checkout_reminder, consent_notice
from cart.factories import CartFactory
from cart.models import Cart, CheckoutVisit, ReminderConsent
from cart.reminder_switch import NOTICE_EMAIL, REMINDER_EMAIL
from cart.services import CartService
from cart.tasks import purge_ended_checkout_visits
from emails import optout, transport
from emails import send as email_send
from emails.log import describe_failure
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    EmailLog,
    EmailOptOut,
    EmailProvider,
    EmailSuppression,
)
from emails.registry import registry
from emails.services import set_switch
from emails.status import Status
from emails.transport import Receipt
from emails.types import Kind
from order.factories.order import OrderFactory
from order.tasks.periodic import send_checkout_abandonment_emails
from tests.utils.checkout_quote import _checkout, _post_order
from tests.utils.checkout_reminders import (
    ADDRESS,
    assert_only_the_tick_is_kept,
    bought_before,
    left_checkout,
    set_reminder_hours,
    tick,
    told_of_consent,
)
from tests.utils.concurrency import in_thread
from tests.utils.emails import resend_answered
from tests.utils.staff import store_staff
from user.factories import UserAccountFactory
from user.factories.subscription import SubscriptionTopicFactory
from user.models.subscription import SubscriptionTopic, UserSubscription
from user.services.gdpr import compile_user_data

pytestmark = pytest.mark.django_db

SHOP = "https://shop.example"
SECONDS = 30
HEADER = "List-Unsubscribe"
#: Refusals that say nothing about the guest's address.
NOT_THE_ADDRESS = [
    smtplib.SMTPAuthenticationError(535, b"bad credentials"),
    smtplib.SMTPSenderRefused(550, b"not yours", "store@example.com"),
    resend_answered(401),
    resend_answered(403),
    resend_answered(422),
]
NOTICE = "notice"
REMINDER = "reminder"


@pytest.fixture(autouse=True)
def steps(settings):
    settings.NUXT_BASE_URL = SHOP
    set_reminder_hours(1, 24)
    mail.outbox.clear()


@pytest.fixture
def cart():
    return Cart.objects.create()


def leave(cart: Cart, *, hours_ago: float = 1, **changes) -> CheckoutVisit:
    """The guest ticks the box and leaves."""
    assert tick(cart, **changes).status_code == 204
    return left_checkout(cart, hours_ago=hours_ago)


def run() -> list[str]:
    """One hourly run: the emails that reached the outbox, by kind."""
    before = len(mail.outbox)
    sent = send_checkout_abandonment_emails.run()
    left = mail.outbox[before:]
    assert len(left) == sent
    return [
        NOTICE if "this consent was given" in each.body else REMINDER
        for each in left
    ]


def pass_time(**delta) -> None:
    """Time passes for every checkout and for what was sent about it."""
    passed = timedelta(**delta)
    CheckoutVisit.objects.update(
        checkout_at=F("checkout_at") - passed,
        informed_at=F("informed_at") - passed,
        last_sent_at=F("last_sent_at") - passed,
    )
    ReminderConsent.objects.update(last_sent_at=F("last_sent_at") - passed)
    EmailLog.objects.update(sent_at=F("sent_at") - passed)


def informed_at(cart: Cart) -> datetime | None:
    return CheckoutVisit.objects.get(cart=cart).informed_at


def subscribe(address: str, *, user=None, confirmed=True, **fields) -> None:
    """*address* subscribed to a newsletter of the store."""
    UserSubscription.objects.create(
        user=user,
        email=address,
        topic=SubscriptionTopicFactory(
            category=SubscriptionTopic.TopicCategory.NEWSLETTER
        ),
        confirmed_at=timezone.now() if confirmed else None,
        **fields,
    )


def tell_of_lists(*lists: list[int]) -> None:
    """The address was told on a cart for each of *lists*, which the store
    had in turn: an email that promised other steps does not count."""
    for steps in lists:
        set_reminder_hours(*steps)
        leave(Cart.objects.create())
        assert run() == [NOTICE]
        CheckoutVisit.objects.all().delete()


class TestWhenItLeaves:
    def test_half_an_hour_after_the_checkout_and_once(self, cart):
        leave(cart, hours_ago=0.4)
        assert run() == []
        assert informed_at(cart) is None

        pass_time(minutes=12)
        before = timezone.now()
        assert run() == [NOTICE]
        assert mail.outbox[-1].to == [ADDRESS]
        assert before <= informed_at(cart) <= timezone.now()
        assert run() == []

    def test_whoever_orders_within_minutes_never_gets_it(self):
        checkout = _checkout(user=False)
        leave(checkout.cart, hours_ago=0.4)
        assert run() == []

        assert _post_order(checkout).status_code == 201
        mail.outbox.clear()
        pass_time(hours=1)

        assert run() == []

    def test_not_for_a_shopper_who_is_at_the_checkout_again(self, cart):
        """Between the list of carts and the claim."""
        leave(cart)
        now = timezone.now()
        [cart_id] = consent_notice.carts_to_tell([1, 24], now)
        CheckoutVisit.objects.update(checkout_at=now)

        assert consent_notice.tell_guest(cart_id, [1, 24], now) is False
        assert mail.outbox == []

    def test_not_when_no_reminder_can_follow_it(self, cart):
        """The last of them could go out 25 hours after the checkout, and
        waits 12 for the email."""
        set_reminder_hours(1)
        leave(cart, hours_ago=13.1)
        assert run() == []

        CheckoutVisit.objects.update(
            checkout_at=timezone.now() - timedelta(hours=12.9)
        )
        assert run() == [NOTICE]

    def test_not_for_a_cart_with_nothing_left_to_order(self, cart):
        leave(cart)
        product = cart.items.get().product
        type(product).objects.filter(pk=product.pk).update(stock=0)
        assert run() == []

        type(product).objects.filter(pk=product.pk).update(stock=5)
        assert run() == [NOTICE]

    def test_an_account_holder_never_gets_it(self):
        user = UserAccountFactory(num_addresses=0, language_code="en")
        bought_before(user)
        left_checkout(CartFactory(user=user, num_cart_items=0))

        assert run() == [REMINDER]


class TestTheReminderWaitsForIt:
    def test_the_first_step_waits_twelve_hours_and_the_next_keeps_its_time(
        self, cart
    ):
        leave(cart)
        assert run() == [NOTICE]

        pass_time(hours=11)
        assert run() == []
        assert CheckoutVisit.objects.get().last_step_hours == 0

        pass_time(hours=1)
        assert run() == [REMINDER]
        pass_time(hours=10)
        assert run() == []
        pass_time(hours=1)
        assert run() == [REMINDER]
        assert_only_the_tick_is_kept(cart)

    def test_of_the_steps_that_waited_the_latest_goes_out_alone(self, cart):
        set_reminder_hours(1, 3, 6)
        leave(cart)
        assert run() == [NOTICE]
        pass_time(hours=12)

        assert run() == [REMINDER]
        assert run() == []

    def test_a_later_visit_needs_no_second_one(self, cart):
        """The consent is the same, whenever the guest comes back."""
        leave(cart)
        assert run() == [NOTICE]
        pass_time(hours=12)
        CheckoutVisit.objects.update(
            checkout_at=timezone.now() - timedelta(hours=1.5)
        )

        assert run() == [REMINDER]


class TestAnotherAddressAfterTheStepWasClaimed:
    """It was told nothing yet, and the reminder opens the cart."""

    def test_before_the_send_nothing_leaves(self, cart):
        told_of_consent(leave(cart))
        claim = checkout_reminder.claim_due_reminder

        def then_another(*args):
            due = claim(*args)
            assert tick(cart, email="new@example.com").status_code == 204
            return due

        with patch(
            "cart.checkout_reminder.claim_due_reminder",
            side_effect=then_another,
        ):
            assert run() == []

        visit = CheckoutVisit.objects.get()
        assert (visit.email, visit.last_step_hours) == ("new@example.com", 0)
        assert not ReminderConsent.objects.exists()

    def test_during_it_the_reminder_goes_to_the_first(self, cart):
        told_of_consent(leave(cart))

        def another_first(*args, **kwargs):
            assert tick(cart, email="new@example.com").status_code == 204
            return email_send.send_email(*args, **kwargs)

        with patch(
            "order.tasks.periodic.send_email", side_effect=another_first
        ):
            assert run() == [REMINDER]

        assert mail.outbox[-1].to == [ADDRESS]


class TestWhatItPromisesHolds:
    """It says how many reminders can follow, and until when."""

    def _later(self) -> list[str]:
        """Everything that leaves in the five days after."""
        left = []
        for _half_a_day in range(10):
            pass_time(hours=12)
            left += run()
        return left

    @pytest.mark.parametrize(
        ("told", "now", "left"),
        [
            ([1], [1, 24, 48, 72], [REMINDER]),
            ([1, 24], [1, 24, 72], [REMINDER, REMINDER]),
            ([1, 24, 48], [1], [REMINDER]),
            ([24], [36], []),
        ],
        ids=["more", "one later", "fewer", "another"],
    )
    def test_when_the_store_changes_its_list(self, cart, told, now, left):
        set_reminder_hours(*told)
        leave(cart)
        assert run() == [NOTICE]

        set_reminder_hours(*now)

        assert self._later() == left

    def test_the_last_step_it_counted_ends_the_consent(self, cart):
        set_reminder_hours(1)
        leave(cart)
        run()
        set_reminder_hours(1, 24)
        pass_time(hours=12)

        assert run() == [REMINDER]
        assert_only_the_tick_is_kept(cart)

    def test_the_address_goes_by_then_though_nothing_could_be_sent(self, cart):
        set_reminder_hours(1)
        leave(cart)
        run()
        cart.items.all().delete()
        set_reminder_hours(1, 168)

        pass_time(hours=23.9)
        assert purge_ended_checkout_visits.run()["addresses"] == 0
        pass_time(hours=0.2)
        assert purge_ended_checkout_visits.run()["addresses"] == 1
        assert_only_the_tick_is_kept(cart)

    def test_whoever_needs_none_follows_the_stores_list(self, cart):
        set_reminder_hours(1)
        subscribe(ADDRESS, status="ACTIVE")
        leave(cart, hours_ago=1.5)
        set_reminder_hours(1, 24)

        assert run() == [REMINDER]
        assert self._later() == [REMINDER]

    def test_an_order_elsewhere_opens_no_second_sequence(self, cart):
        """An address that ordered may be reminded again, but of a consent it
        was told of again: this one's reminders are counted."""
        set_reminder_hours(1, 24, 72)
        leave(cart)
        assert run() == [NOTICE]
        pass_time(hours=12)
        assert run() == [REMINDER]
        pass_time(hours=11)
        assert run() == [REMINDER]
        pass_time(hours=6)
        order = OrderFactory(num_order_items=0, user=None, email=ADDRESS)
        type(order).objects.update(
            created_at=timezone.now() - timedelta(hours=20)
        )
        mail.outbox.clear()
        pass_time(hours=20)
        CheckoutVisit.objects.update(
            checkout_at=timezone.now() - timedelta(hours=2)
        )

        assert self._later() == []
        assert_only_the_tick_is_kept(cart)

    def test_a_new_consent_is_told_of_the_list_by_then(self, cart):
        set_reminder_hours(1)
        leave(cart, email="typo@example.com")
        assert run() == [NOTICE]
        set_reminder_hours(1, 24)

        leave(cart)

        assert run() == [NOTICE]
        assert "At most 2 reminders are sent." in mail.outbox[-1].body
        assert CheckoutVisit.objects.get().told_hours == [1, 24]


class TestAFailedOne:
    def _failing(self, error: Exception):
        return patch("emails.transport.deliver", side_effect=error)

    def test_a_passing_failure_is_tried_again_and_nothing_goes_before(
        self, cart
    ):
        leave(cart)
        with self._failing(smtplib.SMTPServerDisconnected("gone")):
            assert run() == []
            pass_time(hours=12)
            assert run() == []
        assert informed_at(cart) is None

        assert run() == [NOTICE]

    def test_the_next_attempt_is_the_same_delivery(self, cart):
        """The first answer was lost, so the provider may have taken it."""
        leave(cart)
        with patch(
            "emails.transport.deliver",
            side_effect=[
                requests.Timeout("response lost"),
                Receipt(provider=EmailProvider.RESEND),
            ],
        ) as deliver:
            for _hour in range(2):
                send_checkout_abandonment_emails.apply()

        first, second = [
            call.kwargs["message_ref"] for call in deliver.call_args_list
        ]
        assert first == second
        assert EmailLog.objects.get(type_key=NOTICE_EMAIL).uuid == first

    def test_the_next_attempt_says_the_same(self, cart):
        """The first copy may have arrived, and promised that much."""
        set_reminder_hours(1)
        leave(cart)
        with self._failing(requests.Timeout("response lost")):
            assert run() == []
        set_reminder_hours(1, 24, 48)

        assert run() == [NOTICE]
        assert "At most 1 reminder is sent." in mail.outbox[-1].body
        assert CheckoutVisit.objects.get().told_hours == [1]

    def test_there_is_none_when_no_reminder_of_the_first_is_left(self, cart):
        leave(cart)
        with self._failing(requests.Timeout("response lost")):
            assert run() == []
        set_reminder_hours(36)

        assert run() == []
        assert informed_at(cart) is None

    def test_a_worker_that_died_after_the_send_sends_no_second_one(self, cart):
        """The email left and the visit does not say so yet."""
        leave(cart)
        assert run() == [NOTICE]
        CheckoutVisit.objects.update(informed_at=None)

        with patch(
            "emails.transport.deliver", side_effect=transport.deliver
        ) as deliver:
            send_checkout_abandonment_emails.run()

        assert deliver.call_count == 0
        assert informed_at(cart) is not None

    @pytest.mark.parametrize("error", NOT_THE_ADDRESS, ids=describe_failure)
    def test_a_refusal_of_the_stores_own_mail_keeps_the_address(
        self, cart, error
    ):
        leave(cart)
        with self._failing(error):
            assert run() == []
        assert CheckoutVisit.objects.get().email == ADDRESS
        assert informed_at(cart) is None

        pass_time(hours=1)
        assert run() == [NOTICE]

    @pytest.mark.parametrize("error", NOT_THE_ADDRESS, ids=describe_failure)
    def test_nor_does_it_end_the_reminders(self, cart, error):
        told_of_consent(leave(cart))
        with self._failing(error):
            assert run() == []
        visit = CheckoutVisit.objects.get()
        assert (visit.email, visit.last_step_hours) == (ADDRESS, 0)

        pass_time(hours=1)
        assert run() == [REMINDER]

    def test_a_delayed_one_is_not_sent_again(self, cart):
        """Its worker died before the visit was stamped, and the provider is
        still trying."""
        leave(cart)
        assert run() == [NOTICE]
        CheckoutVisit.objects.update(informed_at=None)
        EmailLog.objects.update(status=Status.DELAYED)

        assert run() == []
        assert informed_at(cart) is not None

    def test_a_refused_address_is_not_kept(self, cart):
        leave(cart)
        with self._failing(
            smtplib.SMTPRecipientsRefused({ADDRESS: (550, b"no such user")})
        ):
            assert run() == []
        assert_only_the_tick_is_kept(cart)
        pass_time(hours=23)
        assert run() == []

    def test_one_carts_failure_never_keeps_it_from_the_next(self, cart):
        leave(cart, hours_ago=2)
        leave(Cart.objects.create(), email="other@example.com")

        with patch(
            "emails.transport.deliver",
            side_effect=[
                smtplib.SMTPServerDisconnected("gone"),
                Receipt(provider=EmailProvider.SMTP),
            ],
        ):
            assert send_checkout_abandonment_emails.run() == 1


class TestTheTimeLimit:
    """Celery raises it inside the task, once: a loop that took it for one
    cart's failure ran on until the worker was killed."""

    def _reached(self):
        return patch(
            "emails.transport.deliver", side_effect=SoftTimeLimitExceeded()
        )

    def test_it_ends_the_run_among_these_emails(self, cart):
        leave(cart, hours_ago=2)
        leave(Cart.objects.create(), email="other@example.com")

        with self._reached() as deliver, pytest.raises(SoftTimeLimitExceeded):
            send_checkout_abandonment_emails.run()

        assert deliver.call_count == 1
        assert run() == [NOTICE, NOTICE]

    def test_it_ends_the_run_among_the_reminders_and_spends_no_step(self):
        for address in (ADDRESS, "other@example.com"):
            told_of_consent(leave(Cart.objects.create(), email=address))

        with self._reached() as deliver, pytest.raises(SoftTimeLimitExceeded):
            send_checkout_abandonment_emails.run()

        assert deliver.call_count == 1
        assert set(
            CheckoutVisit.objects.values_list("last_step_hours", "last_sent_at")
        ) == {(0, None)}
        assert run() == [REMINDER, REMINDER]

    def test_the_reminders_go_before_these_emails(self, cart):
        """However many of these are slow, the reminders are reached."""
        leave(cart, hours_ago=3)
        told_of_consent(leave(Cart.objects.create(), email="other@example.com"))

        assert run() == [REMINDER, NOTICE]


class TestWhoGetsNone:
    def test_an_address_that_refused_mail_without_consent_gets_it(self, cart):
        """That refusal says nothing of what the guest ticked since."""
        optout.opt_out(
            ADDRESS,
            MARKETING_WITHOUT_CONSENT,
            source=EmailOptOut.Source.CHECKOUT,
        )
        leave(cart)
        assert run() == [NOTICE]

    @pytest.mark.parametrize("type_key", [REMINDER_EMAIL, EVERY_MARKETING_TYPE])
    def test_an_address_that_refused_the_reminders_does_not(
        self, cart, type_key
    ):
        """In this schema, ``public``, an opt-out does not reach the cart by
        itself, so this is the claim's own check."""
        leave(cart)
        optout.opt_out(ADDRESS, type_key, source=EmailOptOut.Source.LINK)

        assert run() == []
        assert_only_the_tick_is_kept(cart)

    @pytest.mark.parametrize("scope", EmailSuppression.Scope.values)
    def test_an_address_marketing_may_not_reach_does_not(self, cart, scope):
        leave(cart)
        EmailSuppression.objects.create(
            address_hash=optout.address_hash(ADDRESS),
            recipient_masked="g***@e***.com",
            reason=EmailSuppression.Reason.COMPLAINT,
            scope=scope,
        )

        assert run() == []
        assert_only_the_tick_is_kept(cart)

    def test_an_address_reminded_on_another_cart_does_not(self, cart):
        leave(cart)
        ReminderConsent.objects.create(
            sequence="00000000-0000-4000-8000-0000000000d1",
            address_hash=optout.address_hash(ADDRESS),
            last_sent_at=timezone.now(),
        )

        assert run() == []
        assert_only_the_tick_is_kept(cart)

    def test_an_address_that_ordered_elsewhere_does_not(self, cart):
        leave(cart)
        OrderFactory(num_order_items=0, user=None, email=ADDRESS)
        mail.outbox.clear()

        assert run() == []
        assert_only_the_tick_is_kept(cart)

    def test_a_cart_whose_order_waits_for_its_payment_does_not(self, cart):
        leave(cart)
        with patch.object(
            CartService, "orders_awaiting_on", return_value=[object()]
        ):
            assert run() == []
        assert_only_the_tick_is_kept(cart)


class TestAConfirmedNewsletter:
    def test_its_address_is_reminded_without_it(self, cart):
        """Directive 2/2011, article 4(2)(b)(dd)."""
        subscribe(ADDRESS.upper(), status="ACTIVE")
        leave(cart, hours_ago=1.5)

        assert run() == [REMINDER]
        assert informed_at(cart) is None

    def test_though_it_was_told_as_often_as_it_may_be(self, cart):
        """It needs none, so how many it had does not matter."""
        tell_of_lists([1], [1, 48], [1, 72])
        set_reminder_hours(1, 24)
        subscribe(ADDRESS, status="ACTIVE")
        leave(cart, hours_ago=0.6)

        assert run() == []
        assert CheckoutVisit.objects.get(cart=cart).email == ADDRESS
        pass_time(hours=1)
        assert run() == [REMINDER]

    def test_an_account_took_the_subscription_over(self, cart):
        user = UserAccountFactory(num_addresses=0, email=ADDRESS)
        subscribe(ADDRESS, user=user, status="ACTIVE")
        leave(cart, hours_ago=1.5)
        assert run() == [REMINDER]

    @pytest.mark.parametrize(
        ("address", "fields"),
        [
            ("other@example.com", {"status": "ACTIVE"}),
            (ADDRESS, {"status": "PENDING", "confirmed": False}),
            (ADDRESS, {"status": "ACTIVE", "confirmed": False}),
            (ADDRESS, {"status": "UNSUBSCRIBED"}),
        ],
        ids=["another address", "pending", "never confirmed", "unsubscribed"],
    )
    def test_nothing_less_will_do(self, cart, address, fields):
        subscribe(address, **fields)
        leave(cart, hours_ago=1.5)
        assert run() == [NOTICE]

    def test_nor_will_one_an_account_confirmed_at_another_address(self, cart):
        user = UserAccountFactory(num_addresses=0, email="moved@example.com")
        subscribe(ADDRESS, user=user, status="ACTIVE")
        leave(cart, hours_ago=1.5)
        assert run() == [NOTICE]


class TestOnlyWithTheReminders:
    def test_a_store_without_hours_sends_none(self, cart):
        leave(cart)
        set_reminder_hours()
        assert run() == []

    def test_a_store_that_switched_the_reminder_off_sends_none(
        self, cart, switch_reminders_off
    ):
        leave(cart)
        switch_reminders_off()

        assert run() == []
        assert_only_the_tick_is_kept(cart)

    def test_the_pipeline_refuses_it_too(self, cart):
        """Whoever sends it: its gate closes with the reminders."""
        visit = leave(cart)
        visit.told_hours = [1]
        notice = consent_notice.ConsentNotice(visit)
        set_reminder_hours()

        [delivery] = email_send.send_email(NOTICE_EMAIL, notice)

        assert delivery.status is Status.SKIPPED_FEATURE_OFF
        assert mail.outbox == []

    def test_staff_cannot_switch_it_off_by_itself(self, cart, store):
        with pytest.raises(ValidationError) as refused:
            set_switch(
                store_staff(store, is_superuser=True),
                NOTICE_EMAIL,
                enabled=False,
            )
        assert refused.value.error_dict["type_key"][0].code == (
            "email_type_required"
        )
        leave(cart)
        assert run() == [NOTICE]


class TestANewConsent:
    def test_the_same_box_ticked_again_is_no_new_one(self, cart):
        leave(cart)
        assert run() == [NOTICE]
        told = informed_at(cart)

        leave(cart)

        assert run() == []
        assert informed_at(cart) == told

    def test_a_box_ticked_again_once_the_reminders_are_over_is_one(self, cart):
        """Without taking the first back: the storefront sends the same
        address again."""
        leave(cart)
        assert run() == [NOTICE]
        pass_time(hours=12)
        assert run() == [REMINDER]
        before = CheckoutVisit.objects.get()
        pass_time(hours=1)
        order = OrderFactory(num_order_items=0, user=None, email=ADDRESS)
        type(order).objects.update(
            created_at=timezone.now() - timedelta(hours=24)
        )
        mail.outbox.clear()
        pass_time(hours=24)

        leave(cart)

        visit = CheckoutVisit.objects.get()
        assert visit.sequence != before.sequence
        assert (visit.last_step_hours, visit.last_sent_at) == (0, None)
        assert (visit.informed_at, visit.told_hours) == (None, [])
        assert run() == [NOTICE]

    def test_another_address_is_told_of_its_own(self, cart):
        leave(cart, email="typo@example.com")
        assert run() == [NOTICE]
        pass_time(hours=12)

        leave(cart, hours_ago=2)

        assert run() == [NOTICE]
        assert mail.outbox[-1].to == [ADDRESS]

    def test_nobody_can_fill_a_strangers_inbox_with_them(self, cart):
        tell_of_lists([1], [1, 48], [1, 72])
        set_reminder_hours(1, 24)

        leave(cart)
        assert run() == []
        assert_only_the_tick_is_kept(cart)

        pass_time(days=30)
        leave(cart)
        assert run() == [NOTICE]

    def test_a_shopper_who_orders_is_not_taken_for_one(self, cart):
        tell_of_lists([1], [1, 48], [1, 72])
        set_reminder_hours(1, 24)
        pass_time(days=9)
        order = OrderFactory(num_order_items=0, user=None, email=ADDRESS)
        type(order).objects.update(
            created_at=timezone.now() - timedelta(days=1)
        )
        mail.outbox.clear()

        leave(cart)
        assert run() == [NOTICE]

    def test_the_last_one_it_may_get_is_not_taken_for_one_more(self, cart):
        """Its worker died with the email sent and the visit not stamped."""
        tell_of_lists([1], [1, 48])
        set_reminder_hours(1, 24)
        leave(cart)
        assert run() == [NOTICE]
        CheckoutVisit.objects.filter(cart=cart).update(informed_at=None)

        assert run() == []

        visit = CheckoutVisit.objects.get(cart=cart)
        assert visit.email == ADDRESS
        assert visit.informed_at is not None


class TestAnOrderBetweenTheClaimAndTheSend:
    def _placing(self, order):
        """*order* is placed once the email was claimed."""
        send = email_send.send_email

        def order_first(*args, **kwargs):
            order()
            mail.outbox.clear()
            return send(*args, **kwargs)

        return patch(
            "cart.consent_notice.email_send.send_email", side_effect=order_first
        )

    def test_on_this_cart_it_stops_the_email(self):
        checkout = _checkout(user=False)
        leave(checkout.cart)

        with self._placing(lambda: _post_order(checkout)) as sending:
            assert (
                consent_notice.tell_guest(
                    checkout.cart.pk, [1, 24], timezone.now()
                )
                is False
            )

        assert sending.call_count == 1
        assert mail.outbox == []
        assert not CheckoutVisit.objects.exists()

    def test_on_another_device_too(self, cart):
        leave(cart)

        with self._placing(
            lambda: OrderFactory(num_order_items=0, user=None, email=ADDRESS)
        ) as sending:
            assert (
                consent_notice.tell_guest(cart.pk, [1, 24], timezone.now())
                is False
            )

        assert sending.call_count == 1
        assert mail.outbox == []
        assert_only_the_tick_is_kept(cart)

    def test_another_address_meanwhile_is_not_taken_for_told(self, cart):
        leave(cart)
        with self._placing(lambda: tick(cart, email="new@example.com")):
            consent_notice.tell_guest(cart.pk, [1, 24], timezone.now())

        assert mail.outbox == []
        visit = CheckoutVisit.objects.get()
        assert (visit.email, visit.informed_at) == ("new@example.com", None)


@pytest.mark.django_db(transaction=True)
def test_two_workers_at_once_send_one(cart):
    """The second waits while the first one's email is on its way."""
    leave(cart)
    now = timezone.now()
    results: list[bool] = []
    failures: list[BaseException] = []
    on_its_way, release = threading.Event(), threading.Event()
    deliver = transport.deliver

    def slowly(*args, **kwargs):
        on_its_way.set()
        assert release.wait(SECONDS), "the first email was never let go"
        return deliver(*args, **kwargs)

    def tell() -> None:
        results.append(consent_notice.tell_guest(cart.pk, [1, 24], now))

    with patch("emails.transport.deliver", side_effect=slowly):
        first = in_thread(tell, failures)
        try:
            assert on_its_way.wait(SECONDS), "the first worker sent nothing"
            second = in_thread(tell, failures)
            waited = second.blocked_within(SECONDS)
        finally:
            release.set()
        first.finish(SECONDS)
        second.finish(SECONDS)

    assert failures == []
    assert waited, "the second worker did not wait for the first"
    assert sorted(results) == [False, True]
    assert len(mail.outbox) == 1


class TestWhatItSays:
    @pytest.fixture
    def sent(self, cart, store):
        leave(cart)
        assert run() == [NOTICE]
        return mail.outbox[-1]

    def test_it_informs_and_offers_nothing(self, cart, sent):
        html = sent.alternatives[0].content
        product = cart.items.get().product
        for body in (sent.body, html):
            assert "At most 2 reminders are sent." in body
            assert "None is sent later than 2 days after" in body
            assert product.name not in body
            assert "/cart/" not in body
        assert registry.get(NOTICE_EMAIL).kind is Kind.TRANSACTIONAL

    def test_its_links_are_the_withdrawal_and_the_privacy_text(self, sent):
        html = sent.alternatives[0].content
        links = re.findall(r'href="(http[^"]+)"', html)

        assert links == re.findall(r"http\S+", sent.body)
        withdraw, privacy = links
        assert withdraw.startswith(f"{SHOP}/en/email/unsubscribe/")
        assert privacy == f"{SHOP}/en/privacy-policy"

    def test_its_link_ends_the_consent_and_deletes_the_address(
        self, cart, sent
    ):
        match = re.search(r"/unsubscribe/(\S+)", sent.body)
        assert match is not None
        token = match.group(1)

        answer = APIClient().post(f"/api/v1/emails/unsubscribe/{token}")

        assert answer.status_code == 200
        assert_only_the_tick_is_kept(cart)
        pass_time(hours=23)
        assert run() == []

    def test_the_mail_programs_own_button_withdraws_it_too(self, cart, sent):
        """By RFC 8058: a POST to the address in the header."""
        assert sent.extra_headers["List-Unsubscribe-Post"] == (
            "List-Unsubscribe=One-Click"
        )
        url = re.search(r"<(https?://\S+)>", sent.extra_headers[HEADER])[1]
        in_body = re.search(r"/unsubscribe/(\S+)", sent.body)[1]
        assert optout.read_token(url.rsplit("/", 1)[1]) == (
            optout.read_token(in_body)
        )

        answer = APIClient().post(
            urlsplit(url).path,
            "List-Unsubscribe=One-Click",
            content_type="application/x-www-form-urlencoded",
        )

        assert answer.status_code == 200
        assert_only_the_tick_is_kept(cart)

    def test_the_customers_export_says_when(self, cart):
        user = UserAccountFactory(num_addresses=0, email=ADDRESS)
        user.emailaddress_set.update_or_create(
            email=ADDRESS, defaults={"verified": True}
        )
        leave(cart)
        run()

        [visit] = compile_user_data(user)["checkout_visits"]

        informed = informed_at(cart)
        assert informed is not None
        assert visit["told_of_consent_at"] == informed.isoformat()
        assert visit["told_reminder_hours"] == [1, 24]
