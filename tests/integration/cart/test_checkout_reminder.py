"""The reminder to a shopper who left the checkout (django#1082).

When each step goes out, who may get one, what ends the sequence, and that a
step leaves once whatever runs beside it.
"""

from __future__ import annotations

import smtplib
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import requests
from django.conf import settings
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from django.db.models import F
from django.urls import reverse
from django.utils import timezone
from extra_settings.models import Setting
from knox.models import AuthToken
from rest_framework.test import APIClient

from cart import checkout_reminder
from cart.agent_token import mint_cart_token
from cart.factories import CartFactory, CartItemFactory
from cart.models import Cart, CheckoutVisit
from cart.reminder_switch import HOURS_SETTING, REMINDER_EMAIL
from cart.tasks import purge_ended_checkout_visits
from emails import optout
from emails.models import EmailLog, EmailOptOut, EmailProvider
from emails.transport import Receipt
from order.checkout.service import CheckoutService
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models import Order
from order.models.stock_reservation import StockReservation
from order.tasks.periodic import send_checkout_abandonment_emails
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from tests.utils.checkout import priced
from tests.utils.checkout_quote import (
    _address,
    _checkout,
    _choices,
    _post_order,
    _post_quote,
)
from tests.utils.checkout_reminders import (
    bought_before,
    left_checkout,
    past_order,
    set_reminder_hours,
)
from tests.utils.concurrency import in_thread, race
from tests.utils.legal import checkout_acceptance
from tests.utils.store_settings import switch_store_settings
from user.factories import UserAccountFactory
from user.factories.subscription import SubscriptionTopicFactory
from user.models.subscription import SubscriptionTopic, UserSubscription

pytestmark = pytest.mark.django_db

SECONDS = 30


@pytest.fixture(autouse=True)
def steps():
    set_reminder_hours(1, 24)
    mail.outbox.clear()


@pytest.fixture
def shopper():
    user = UserAccountFactory(num_addresses=0, language_code="en")
    bought_before(user)
    return user


@pytest.fixture
def cart(shopper):
    return CartFactory(user=shopper, num_cart_items=0)


def run() -> int:
    """One hourly run; how many reminders it says it sent, which is what
    reached the outbox."""
    before = len(mail.outbox)
    sent = send_checkout_abandonment_emails.run()
    assert len(mail.outbox) - before == sent
    return sent


def purge() -> int:
    """One run of the sweep; how many visits it deleted."""
    deleted = purge_ended_checkout_visits.run()
    assert deleted["consents"] == 0
    return deleted["visits"]


def ago(**delta) -> datetime:
    return timezone.now() - timedelta(**delta)


def later(visit: CheckoutVisit, **delta) -> None:
    """Time passes for *visit* and what was sent about it."""
    visit.refresh_from_db()
    passed = timedelta(**delta)
    CheckoutVisit.objects.filter(pk=visit.pk).update(
        checkout_at=visit.checkout_at - passed,
        last_sent_at=visit.last_sent_at and visit.last_sent_at - passed,
    )
    EmailLog.objects.update(sent_at=F("sent_at") - passed)


class TestWhenEachStepGoesOut:
    def test_one_after_an_hour_one_after_a_day_and_no_more(self, cart):
        visit = left_checkout(cart, hours_ago=0.9)
        assert run() == 0

        later(visit, minutes=10)
        assert run() == 1
        assert run() == 0, "the first step was sent twice"

        later(visit, hours=22)
        assert run() == 0, "the second step came early"

        later(visit, hours=1)
        assert run() == 1
        later(visit, hours=1)
        assert run() == 0
        assert [message.to for message in mail.outbox] == [
            [cart.user.email]
        ] * 2

    def test_steps_that_fell_due_together_are_one_email(self, cart):
        visit = left_checkout(cart, hours_ago=25)

        assert run() == 1
        assert run() == 0
        visit.refresh_from_db()
        assert visit.last_step_hours == 24

    def test_a_step_is_sent_late_only_within_its_catch_up_time(
        self, cart, settings
    ):
        settings.CHECKOUT_REMINDER_CATCH_UP_HOURS = 3
        visit = left_checkout(cart, hours_ago=1 + 3.1)
        assert run() == 0, "the first step was past its time"

        later(visit, hours=22)
        assert run() == 1, "the second step was within its own"

    def test_the_last_step_is_not_sent_past_its_time(self, cart, settings):
        settings.CHECKOUT_REMINDER_CATCH_UP_HOURS = 3
        left_checkout(cart, hours_ago=24 + 3.1)
        assert run() == 0

    def test_no_steps_no_reminder(self, cart):
        set_reminder_hours()
        left_checkout(cart)
        assert run() == 0

    def test_a_store_sends_none_until_it_chooses_to(self, cart):
        # Mail to a store's customers never starts by itself on a deploy.
        declared = {
            entry["name"]: entry["value"]
            for entry in settings.EXTRA_SETTINGS_DEFAULTS
        }
        assert declared[HOURS_SETTING] == []

        Setting.objects.filter(name=HOURS_SETTING).delete()
        left_checkout(cart)
        assert run() == 0

    @pytest.mark.parametrize("changed", [(1, 2, 24), (1, 2), (2, 24)])
    def test_a_changed_list_never_sends_an_earlier_step_late(
        self, cart, changed
    ):
        set_reminder_hours(24)
        visit = left_checkout(cart, hours_ago=24.5)
        assert run() == 1

        set_reminder_hours(*changed)
        assert run() == 0
        later(visit, hours=1)
        assert run() == 0

    def test_a_step_before_the_last_email_is_not_due(self, cart):
        """The first step went out late, after the time of a step the store
        then added between it and the next."""
        visit = left_checkout(cart, hours_ago=6)
        assert run() == 1

        set_reminder_hours(1, 5, 24)
        assert run() == 0

        later(visit, hours=18.5)
        assert run() == 1

    def test_a_return_within_a_day_goes_on_from_the_next_step(self, cart):
        visit = left_checkout(cart, hours_ago=2)
        assert run() == 1

        # Back at the checkout an hour after the reminder, and gone again.
        later(visit, hours=3)
        CheckoutVisit.objects.update(checkout_at=ago(hours=2))
        assert run() == 0, "the first step went out again"

        later(visit, hours=22.5)
        assert run() == 1

    def test_a_return_after_a_day_starts_again(self, cart):
        visit = left_checkout(cart, hours_ago=25)
        assert run() == 1
        later(visit, hours=30)

        CheckoutVisit.objects.update(checkout_at=ago(hours=2))
        assert run() == 1

    def test_a_new_cart_within_a_day_of_a_reminder_waits(self, cart):
        """The last step's cart went with its visit; the account did not."""
        left_checkout(cart, hours_ago=25)
        assert run() == 1
        user = cart.user
        cart.delete()

        visit = left_checkout(CartFactory(user=user, num_cart_items=0))
        assert run() == 0
        EmailLog.objects.update(sent_at=ago(hours=25))
        assert run() == 1
        assert visit.pk != cart.pk


class TestWhoMayGetOne:
    """Law 3471/2006 art. 11(3): an account only once it bought here."""

    @pytest.fixture
    def shopper(self):
        return UserAccountFactory(num_addresses=0, language_code="en")

    def test_an_account_that_never_bought_gets_none(self, cart):
        left_checkout(cart)
        assert run() == 0

    @pytest.mark.parametrize(
        ("status", "payment_status", "allowed"),
        [
            (OrderStatus.COMPLETED, PaymentStatus.COMPLETED, True),
            (OrderStatus.PROCESSING, PaymentStatus.COMPLETED, True),
            (OrderStatus.DELIVERED, PaymentStatus.PENDING, True),
            (OrderStatus.COMPLETED, PaymentStatus.PARTIALLY_REFUNDED, True),
            (OrderStatus.PENDING, PaymentStatus.PENDING, False),
            (OrderStatus.SHIPPED, PaymentStatus.PENDING, False),
            (OrderStatus.CANCELED, PaymentStatus.COMPLETED, False),
            (OrderStatus.RETURNED, PaymentStatus.COMPLETED, False),
            (OrderStatus.REFUNDED, PaymentStatus.REFUNDED, False),
            (OrderStatus.DELIVERED, PaymentStatus.REFUNDED, False),
        ],
    )
    def test_a_completed_purchase_makes_a_customer(
        self, cart, status, payment_status, allowed
    ):
        past_order(cart.user, status=status, payment_status=payment_status)
        left_checkout(cart)

        assert run() == int(allowed)

    def test_somebody_elses_purchase_makes_nobody_a_customer(self, cart):
        past_order(
            UserAccountFactory(num_addresses=0),
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.COMPLETED,
        )
        left_checkout(cart)

        assert run() == 0

    def test_a_newsletter_subscription_makes_nobody_a_customer(self, cart):
        """Its consent is to news and offers, not to a message about the
        cart."""
        UserSubscription.objects.create(
            user=cart.user,
            topic=SubscriptionTopicFactory(
                category=SubscriptionTopic.TopicCategory.NEWSLETTER,
                is_default=False,
            ),
            status=UserSubscription.SubscriptionStatus.ACTIVE,
        )
        left_checkout(cart)

        assert run() == 0

    def test_an_opt_out_wins_over_a_purchase(self, cart):
        bought_before(cart.user)
        optout.opt_out(
            cart.user.email, REMINDER_EMAIL, source=EmailOptOut.Source.LINK
        )
        left_checkout(cart)

        assert run() == 0

    def test_a_guest_gets_none(self):
        left_checkout(Cart.objects.create())
        assert run() == 0

    def test_no_account_holder_does_while_the_store_has_no_accounts(self, cart):
        bought_before(cart.user)
        switch_store_settings(CUSTOMER_ACCOUNTS_ENABLED=False)
        left_checkout(cart)

        assert run() == 0


class TestWhatTheEmailOffers:
    def test_only_what_can_still_be_ordered(self, cart):
        def line(name, quantity=1, **product):
            row = ProductFactory(
                num_images=0,
                num_reviews=0,
                **{"active": True, "stock": 5, **product},
            )
            row.set_current_language("en")
            row.name = name
            row.save()
            CartItemFactory(cart=cart, product=row, quantity=quantity)

        line("Still here")
        line("Sold out", stock=0)
        line("Too few left", quantity=3, stock=2)
        line("Withdrawn", active=False)
        left_checkout(cart)

        assert run() == 1

        body = mail.outbox[-1].body
        assert "Still here" in body
        for gone in ("Sold out", "Too few left", "Withdrawn"):
            assert gone not in body

    def test_a_sold_out_cart_waits_and_goes_out_when_stock_returns(self, cart):
        product = ProductFactory(
            active=True, stock=0, num_images=0, num_reviews=0
        )
        left_checkout(cart, product=product)
        assert run() == 0

        type(product).objects.filter(pk=product.pk).update(stock=1)
        assert run() == 1

    @pytest.mark.parametrize("own_hold", [True, False])
    def test_only_another_carts_hold_takes_a_line_away(self, cart, own_hold):
        product = ProductFactory(
            active=True, stock=1, num_images=0, num_reviews=0
        )
        line = CartItemFactory(cart=cart, product=product, quantity=1)
        holder = cart if own_hold else Cart.objects.create()
        StockReservation.objects.create(
            product=product,
            quantity=1,
            session_id=str(holder.uuid),
            expires_at=timezone.now() + timedelta(minutes=15),
        )

        offered = checkout_reminder.offered_lines(cart)

        assert offered == ([line] if own_hold else [])

    def test_an_emptied_cart_sends_nothing(self, cart):
        left_checkout(cart)
        cart.items.all().delete()
        assert run() == 0


class TestAnOrderEndsIt:
    def test_an_order_placed_between_the_steps(self):
        checkout = _checkout()
        bought_before(checkout.user)
        # What stays in the cart keeps the cart: the order still ends it.
        visit = left_checkout(checkout.cart, hours_ago=2)
        assert run() == 1

        response = _post_order(checkout)

        assert response.status_code == 201, response.content
        assert not CheckoutVisit.objects.filter(pk=visit.pk).exists()

    def test_one_that_waits_for_its_online_payment(self):
        """Its cart is kept until the payment, and the order still ends the
        sequence: placed, returned by the same checkout made again, and for
        as long as it can be paid."""
        checkout = _checkout()
        bought_before(checkout.user)
        viva = PayWayFactory.create_online_payment("viva_wallet")
        acceptance = checkout_acceptance()

        def place() -> Order:
            left_checkout(checkout.cart, hours_ago=2)
            return CheckoutService.create_order_from_cart(
                **priced(
                    legal_acceptance=acceptance,
                    cart=checkout.cart,
                    shipping_address=_address(checkout),
                    pay_way=viva,
                    user=checkout.user,
                )
            )

        order = place()
        assert Cart.objects.filter(pk=checkout.cart.pk).exists()
        assert not CheckoutVisit.objects.exists()

        assert place().pk == order.pk
        assert not CheckoutVisit.objects.exists()

        # Back at the checkout and gone, while the payment is still open.
        Order.objects.update(created_at=ago(hours=5))
        left_checkout(checkout.cart, hours_ago=2)
        mail.outbox.clear()
        assert run() == 0
        assert not CheckoutVisit.objects.exists()

        Order.objects.update(
            status=OrderStatus.CANCELED, payment_status=PaymentStatus.CANCELED
        )
        assert run() == 0

    def test_one_placed_on_another_device(self, cart):
        left_checkout(cart)
        OrderFactory(
            num_order_items=0, user=None, email=cart.user.email.upper()
        )
        mail.outbox.clear()

        assert run() == 0

    def test_an_order_from_before_this_checkout_does_not(self, cart):
        past_order(cart.user, status=OrderStatus.PROCESSING)
        left_checkout(cart)

        assert run() == 1


class TestAFailedSend:
    def _failing(self, error: Exception):
        return patch("emails.transport.deliver", side_effect=error)

    def test_a_passing_failure_is_tried_again_by_the_next_run(self, cart):
        visit = left_checkout(cart)
        with self._failing(smtplib.SMTPServerDisconnected("gone")):
            assert run() == 0
        visit.refresh_from_db()
        assert (visit.last_step_hours, visit.last_sent_at) == (0, None)

        assert run() == 1

    def test_the_next_runs_attempt_is_the_same_delivery(self, cart):
        """The first answer was lost, so the provider may have taken the
        email: the second run, another task, names the same one."""
        left_checkout(cart)
        lost = requests.Timeout("response lost")

        with patch(
            "emails.transport.deliver",
            side_effect=[lost, Receipt(provider=EmailProvider.RESEND)],
        ) as deliver:
            for _hour in range(2):
                send_checkout_abandonment_emails.apply()

        first, second = [
            call.kwargs["message_ref"] for call in deliver.call_args_list
        ]
        assert first == second
        assert EmailLog.objects.get(type_key=REMINDER_EMAIL).uuid == first

    def test_a_new_address_is_another_delivery(self, cart):
        """Taken for the first one, it would be "sent" and never leave."""
        left_checkout(cart)
        lost = requests.Timeout("response lost")

        with patch(
            "emails.transport.deliver",
            side_effect=[lost, Receipt(provider=EmailProvider.RESEND)],
        ) as deliver:
            send_checkout_abandonment_emails.apply()
            cart.user.email = "moved@example.com"
            cart.user.save()
            send_checkout_abandonment_emails.apply()

        first, second = deliver.call_args_list
        assert second.kwargs["to"] == ["moved@example.com"]
        assert first.kwargs["message_ref"] != second.kwargs["message_ref"]

    def test_each_step_is_a_delivery_of_its_own(self, cart):
        visit = left_checkout(cart)
        assert run() == 1
        later(visit, hours=22)
        assert run() == 1

        assert EmailLog.objects.filter(type_key=REMINDER_EMAIL).count() == 2

    def test_a_refused_address_is_not(self, cart):
        visit = left_checkout(cart)
        refused = smtplib.SMTPRecipientsRefused(
            {cart.user.email: (550, b"no such user")}
        )
        with self._failing(refused):
            assert run() == 0

        visit.refresh_from_db()
        assert visit.last_step_hours == 1
        assert run() == 0

    def test_one_carts_failure_never_keeps_the_mail_from_the_next(self, cart):
        other = UserAccountFactory(num_addresses=0, language_code="en")
        bought_before(other)
        left_checkout(cart, hours_ago=4)
        left_checkout(CartFactory(user=other, num_cart_items=0), hours_ago=3)
        from_real = checkout_reminder.offered_lines

        with patch(
            "cart.emails.offered_lines",
            side_effect=[
                RuntimeError("broken"),
                from_real(Cart.objects.get(user=other)),
            ],
        ):
            assert run() == 1

        assert [message.to for message in mail.outbox] == [[other.email]]


@pytest.mark.django_db(transaction=True)
class TestTwoAtOnce:
    def test_two_workers_send_a_step_once(self, cart):
        left_checkout(cart)

        sent, failures = race(send_checkout_abandonment_emails.run, workers=3)

        assert failures == []
        assert sorted(sent) == [0, 0, 1]
        assert len(mail.outbox) == 1

    def test_an_order_being_placed_is_waited_for_and_then_seen(self, cart):
        visit = left_checkout(cart)
        now = timezone.now()
        claimed: list[object] = []
        failures: list[BaseException] = []

        with transaction.atomic():
            Cart.objects.select_for_update().get(pk=cart.pk)
            claim = in_thread(
                lambda: claimed.append(
                    checkout_reminder.claim_due_reminder(cart.pk, [1], now)
                ),
                failures,
            )
            assert claim.blocked_within(SECONDS)
            checkout_reminder.end_reminders(cart)
        claim.finish(SECONDS)

        assert failures == []
        assert claimed == [None]
        assert not CheckoutVisit.objects.filter(pk=visit.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_a_visit_another_request_holds_does_not_hold_up_the_quote(cart):
    visit = left_checkout(cart)
    failures: list[BaseException] = []

    with transaction.atomic():
        CheckoutVisit.objects.select_for_update().get(pk=visit.pk)
        quoting = in_thread(
            lambda: checkout_reminder.note_checkout_visit(cart), failures
        )
        quoting.finish(SECONDS)

    assert failures == []
    visit.refresh_from_db()
    assert visit.checkout_at < ago(hours=2)


class TestTheCheckoutIsRecorded:
    def test_a_signed_in_shoppers_quote_is_a_visit(self):
        checkout = _checkout()
        before = timezone.now()

        assert _post_quote(checkout, **_choices(checkout)).status_code == 200

        visit = CheckoutVisit.objects.get()
        assert visit.cart_id == checkout.cart.pk
        assert before <= visit.checkout_at <= timezone.now()

    def test_a_later_quote_moves_it_and_keeps_the_steps(self):
        checkout = _checkout()
        visit = left_checkout(checkout.cart, hours_ago=5)
        CheckoutVisit.objects.update(
            last_step_hours=1, last_sent_at=ago(hours=4)
        )
        sequence = visit.sequence
        before = timezone.now()

        _post_quote(checkout, **_choices(checkout))

        visit.refresh_from_db()
        assert visit.checkout_at >= before
        assert (visit.sequence, visit.last_step_hours) == (sequence, 1)

    def test_the_quotes_of_one_visit_write_it_once(self):
        checkout = _checkout()
        _post_quote(checkout, **_choices(checkout))
        first = CheckoutVisit.objects.get().checkout_at

        _post_quote(checkout, **_choices(checkout))
        assert CheckoutVisit.objects.get().checkout_at == first

        CheckoutVisit.objects.update(checkout_at=ago(minutes=6))
        _post_quote(checkout, **_choices(checkout))
        assert CheckoutVisit.objects.get().checkout_at > first

    def test_a_visit_that_cannot_be_written_never_fails_the_quote(self):
        checkout = _checkout()
        with patch.object(
            type(CheckoutVisit.objects),
            "bulk_create",
            side_effect=OperationalError("down"),
        ):
            answer = _post_quote(checkout, **_choices(checkout))

        assert answer.status_code == 200
        assert not CheckoutVisit.objects.exists()

    def test_a_refused_quote_is_still_a_visit(self):
        checkout = _checkout()

        refused = _post_quote(checkout, pay_way_id=999_999)

        assert refused.status_code == 404
        assert CheckoutVisit.objects.count() == 1

    def test_a_guests_quote_is_not(self):
        checkout = _checkout(user=False)
        assert _post_quote(checkout, **_choices(checkout)).status_code == 200
        assert not CheckoutVisit.objects.exists()

    def test_the_assistants_quote_is_not(self):
        """It asks with a cart token, whose owner may not be at the
        checkout at all."""
        checkout = _checkout()
        token = mint_cart_token(
            checkout.cart, AuthToken.objects.create(user=checkout.user)[0]
        )

        answer = APIClient().post(
            reverse("cart-quote"),
            _choices(checkout),
            format="json",
            HTTP_X_CART_TOKEN=token,
        )

        assert answer.status_code == 200, answer.content
        assert not CheckoutVisit.objects.exists()

    def test_nothing_is_kept_while_the_store_sends_no_reminder(self):
        set_reminder_hours()
        checkout = _checkout()
        assert _post_quote(checkout, **_choices(checkout)).status_code == 200
        assert not CheckoutVisit.objects.exists()


class TestThePurge:
    def test_it_deletes_what_no_reminder_can_follow(self, cart, settings):
        settings.CHECKOUT_REMINDER_CATCH_UP_HOURS = 3
        visit = left_checkout(cart, hours_ago=26.9)
        assert purge() == 0

        later(visit, minutes=12)
        assert purge() == 1
        assert Cart.objects.filter(pk=cart.pk).exists()

    def test_it_deletes_every_visit_once_the_store_sends_none(self, cart):
        left_checkout(cart, hours_ago=0)
        set_reminder_hours()
        assert purge() == 1

    def test_a_visit_whose_cart_an_older_release_deleted_harms_nothing(
        self, cart
    ):
        """The database keeps no constraint, so the release from before
        this table can go on deleting carts."""
        left_checkout(cart)
        cart.items.all().delete()
        Cart.objects.filter(pk=cart.pk)._raw_delete("default")
        with connection.cursor() as cursor:
            # What the commit of that delete would check.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

        assert run() == 0
        later(CheckoutVisit.objects.get(), hours=48)
        assert purge() == 1


@pytest.mark.parametrize(
    ("value", "valid"), [([1, 24], True), ([24, 1], False)]
)
def test_an_invalid_list_is_refused_where_it_is_saved(value, valid):
    """The row carries the validator's path, as the migrate writes it."""
    declared = next(
        entry
        for entry in settings.EXTRA_SETTINGS_DEFAULTS
        if entry["name"] == HOURS_SETTING
    )
    row = Setting.objects.get(name=HOURS_SETTING)
    row.validator = declared["validator"]
    row.value_json = value

    if valid:
        row.full_clean()
        return
    with pytest.raises(ValidationError):
        row.full_clean()
