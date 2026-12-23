"""A buyer refuses marketing email at the checkout (django#1199).

``marketingOptOut`` on the order stops the mail a store may send without
asking first, for the order's address, and nothing the buyer asked for. It
is recorded with the order or not at all.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from extra_settings.models import Setting
from rest_framework import status

from cart.factories import CartFactory
from cart.models import Cart
from emails import optout
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    EmailOptOut,
)
from emails.recipients import Recipient
from emails.send import send_email
from emails.status import Status
from order.checkout.service import CheckoutService
from order.enum.status import OrderStatus, PaymentStatus
from order.models import Order, OrderHistory
from order.tasks.periodic import (
    send_checkout_abandonment_emails,
    send_review_request_emails,
)
from pay_way.factories import PayWayFactory
from product.models.alert import ProductAlert, ProductAlertKind
from tests.utils.checkout_quote import _checkout, _post_order
from tests.utils.checkout_reminders import (
    bought_before,
    guest_bought,
    left_checkout,
    set_reminder_hours,
)
from tests.utils.emails import open_email_gates  # noqa: F401
from tests.utils.fake_stripe import fake_stripe
from user.factories.subscription import (
    SubscriptionTopicFactory,
    UserSubscriptionFactory,
)
from user.models.account import UserAccount
from user.models.subscription import SubscriptionTopic, UserSubscription
from user.tasks import send_inactive_user_notifications

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("checkout_legal_documents", "open_email_gates"),
]

ADDRESS = "eleni@example.com"
REVIEW_DELAY = 8


def refusals(address: str = ADDRESS) -> list[tuple[str, str]]:
    return list(
        EmailOptOut.objects.filter(
            address_hash=optout.address_hash(address)
        ).values_list("type_key", "source")
    )


REFUSED = [(MARKETING_WITHOUT_CONSENT, EmailOptOut.Source.CHECKOUT)]


def place(checkout, **extra) -> Order:
    response = _post_order(checkout, **extra)
    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert "marketingOptOut" not in response.json()
    return Order.objects.get(pk=response.json()["id"])


def account_checkout():
    """A customer of the store who orders with their account's address."""
    checkout = _checkout()
    UserAccount.objects.filter(pk=checkout.user.pk).update(
        email=ADDRESS, last_login=timezone.now() - timedelta(days=70)
    )
    checkout.user.refresh_from_db()
    return checkout


def was_delivered(order: Order) -> None:
    Setting.objects.update_or_create(
        name="REVIEW_REQUEST_DELAY_DAYS",
        defaults={
            "value_type": Setting.TYPE_INT,
            "value_int": REVIEW_DELAY,
        },
    )
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.DELIVERED, payment_status=PaymentStatus.COMPLETED
    )
    OrderHistory.log_status_change(
        order, OrderStatus.SHIPPED, OrderStatus.DELIVERED
    )
    OrderHistory.objects.filter(
        order=order, change_type="STATUS", new_value__status="DELIVERED"
    ).update(created_at=timezone.now() - timedelta(days=REVIEW_DELAY, hours=1))


class TestWhatItStops:
    """Each case also runs without the refusal, which sends the mail: the
    refusal, not the set-up, is what stops it."""

    @pytest.mark.parametrize(
        ("refuses", "sent"), [(False, 1), (True, 0)], ids=["silent", "refuses"]
    )
    @pytest.mark.parametrize("buyer", ["guest", "account"])
    def test_the_review_request(self, buyer, refuses, sent):
        checkout = (
            _checkout(user=False) if buyer == "guest" else account_checkout()
        )
        Setting.objects.update_or_create(
            name="PRODUCT_REVIEWS_PURCHASE_REQUIRED",
            defaults={"value_type": Setting.TYPE_BOOL, "value_bool": False},
        )
        order = place(checkout, marketing_opt_out=refuses)
        was_delivered(order)
        mail.outbox.clear()

        assert send_review_request_emails.run()["sent"] == sent
        assert len(mail.outbox) == sent

    @pytest.mark.parametrize(
        ("refuses", "sent"), [(False, 1), (True, 0)], ids=["silent", "refuses"]
    )
    def test_the_re_engagement_email(self, refuses, sent):
        checkout = account_checkout()
        bought_before(checkout.user)
        place(checkout, marketing_opt_out=refuses)
        mail.outbox.clear()

        assert send_inactive_user_notifications()["emails_sent"] == sent
        assert [m.to for m in mail.outbox] == [[ADDRESS]] * sent

    @pytest.mark.parametrize(
        ("refuses", "sent"), [(False, 1), (True, 0)], ids=["silent", "refuses"]
    )
    def test_an_accounts_checkout_reminder(self, refuses, sent):
        set_reminder_hours(1)
        checkout = account_checkout()
        bought_before(checkout.user)
        order = place(checkout, marketing_opt_out=refuses)
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=30)
        )
        left_checkout(CartFactory(user=checkout.user, num_cart_items=0))
        mail.outbox.clear()

        assert send_checkout_abandonment_emails.run() == sent
        assert len(mail.outbox) == sent


class TestWhatItLeaves:
    def test_a_confirmed_newsletter_and_the_account_flag(self):
        checkout = account_checkout()
        subscription = UserSubscriptionFactory(
            user=checkout.user,
            topic=SubscriptionTopicFactory(
                category=SubscriptionTopic.TopicCategory.NEWSLETTER,
                is_default=False,
            ),
        )

        place(checkout, marketing_opt_out=True)

        assert refusals() == REFUSED
        subscription.refresh_from_db()
        assert subscription.status == (
            UserSubscription.SubscriptionStatus.ACTIVE
        )
        checkout.user.refresh_from_db()
        assert checkout.user.marketing_opted_out_at is None

    def test_a_product_alert_they_asked_for(self):
        checkout = account_checkout()
        place(checkout, marketing_opt_out=True)
        alert = ProductAlert.objects.create(
            user=checkout.user,
            product=checkout.product,
            kind=ProductAlertKind.RESTOCK,
        )

        [delivery] = send_email("product.restock_alert", alert)

        assert delivery.status is Status.SENT

    def test_a_guests_tick_at_a_later_checkout(self, client):
        """The box asks for the reminder: consent of its own, given after a
        refusal at an earlier order."""
        set_reminder_hours(1)
        order = place(_checkout(user=False), marketing_opt_out=True)
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        cart = Cart.objects.create()
        response = client.post(
            reverse("cart-checkout-reminder"),
            {"email": ADDRESS, "consent": True, "consentText": "Remind me."},
            content_type="application/json",
            headers={"X-Cart-Id": str(cart.uuid)},
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        left_checkout(cart)
        mail.outbox.clear()

        assert send_checkout_abandonment_emails.run() == 1
        assert [m.to for m in mail.outbox] == [[ADDRESS]]

    def test_another_address(self):
        place(_checkout(user=False), marketing_opt_out=True)
        guest_bought("other@example.com")

        [delivery] = send_email(
            "user.reengagement",
            UserAccount(email="other@example.com", username="other"),
            recipient=Recipient("other@example.com", "en"),
        )

        assert delivery.status is Status.SENT


class TestWhenItIsRecorded:
    @pytest.mark.parametrize("extra", [{}, {"marketing_opt_out": False}])
    def test_an_order_that_says_nothing_or_false_records_nothing(self, extra):
        place(_checkout(user=False), **extra)

        assert not EmailOptOut.objects.exists()

    def test_false_does_not_lift_an_earlier_refusal(self):
        place(_checkout(user=False), marketing_opt_out=True)

        place(_checkout(user=False), marketing_opt_out=False)

        assert refusals() == REFUSED

    def test_a_signed_in_buyer_refuses_for_their_account_too(self):
        """The order names another address than the account's; the
        re-engagement mail goes to the account's."""
        checkout = _checkout()
        assert checkout.user.email != ADDRESS

        place(checkout, marketing_opt_out=True)

        assert refusals() == REFUSED
        assert refusals(checkout.user.email) == REFUSED

    def test_an_order_that_refused_nothing_takes_no_other_ones_along(self):
        """Its address is corrected after another order of the address
        refused."""
        silent = place(_checkout(user=False))
        place(_checkout(user=False), marketing_opt_out=True)

        silent.email = "corrected@example.com"
        silent.save()

        assert refusals("corrected@example.com") == []

    def test_an_order_that_refused_again_takes_it_along(self):
        """The address keeps the row of the first refusal, which is older than
        the order."""
        place(_checkout(user=False), marketing_opt_out=True)
        again = place(_checkout(user=False), marketing_opt_out=True)

        again.email = "corrected@example.com"
        again.save()

        assert refusals("corrected@example.com") == REFUSED

    @pytest.mark.parametrize("refuses", [True, False])
    def test_the_order_and_the_buyers_account_note_it_as_their_own(
        self, refuses
    ):
        checkout = _checkout()

        order = place(checkout, marketing_opt_out=refuses)

        checkout.user.refresh_from_db()
        assert order.recorded_marketing_refusal is refuses
        assert checkout.user.recorded_marketing_refusal is refuses

    def test_refusing_twice_is_one_row(self):
        place(_checkout(user=False), marketing_opt_out=True)
        place(_checkout(user=False), marketing_opt_out=True)

        assert refusals() == REFUSED

    def test_it_is_kept_beside_an_unsubscribe_from_everything(self):
        optout.opt_out(
            ADDRESS, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK
        )

        place(_checkout(user=False), marketing_opt_out=True)

        assert sorted(refusals()) == sorted(
            [(EVERY_MARKETING_TYPE, EmailOptOut.Source.LINK), *REFUSED]
        )

    def test_a_refused_order_records_nothing(self):
        response = _post_order(
            _checkout(user=False),
            expected_total={"amount": "1.00", "currency": "EUR"},
            marketing_opt_out=True,
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert not Order.objects.exists()
        assert not EmailOptOut.objects.exists()

    def test_an_order_that_rolls_back_takes_it_along(self):
        """The transaction fails after the refusal was written."""
        record = CheckoutService._refuse_marketing
        written = []

        def record_then_fail(order, **kwargs):
            record(order, **kwargs)
            written.extend(refusals())
            raise RuntimeError("the database went away")

        checkout = _checkout(user=False)
        with patch.object(
            CheckoutService, "_refuse_marketing", side_effect=record_then_fail
        ):
            response = _post_order(checkout, marketing_opt_out=True)

        assert written == REFUSED
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Order.objects.exists()
        assert not EmailOptOut.objects.exists()

    def test_the_same_checkout_made_again_records_it(self):
        """The repeat resumes the unpaid order (#694); the buyer refused the
        second time only."""
        checkout = _checkout(user=False)
        checkout.pay_way = PayWayFactory.create_online_payment("stripe")
        with fake_stripe():
            first = place(checkout)
            assert refusals() == []

            again = place(checkout, marketing_opt_out=True)

        assert again.pk == first.pk
        assert again.recorded_marketing_refusal is True
        assert refusals() == REFUSED
