"""A guest is reminded only when they ticked the checkout's box (django#1092).

What is kept and when it goes, who is told what, and that the link in the
email opens that guest's cart and nobody else's.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from cart import checkout_reminder
from cart.checkout_reminder import REMINDER_EMAIL
from cart.factories import CartFactory
from cart.models import Cart, CheckoutVisit
from cart.tasks import purge_ended_checkout_visits
from emails import optout
from emails.models import EmailLog, EmailOptOut
from emails.services import set_switch
from order.factories.order import OrderFactory
from order.tasks.periodic import send_checkout_abandonment_emails
from tests.utils.checkout_quote import (
    _checkout,
    _choices,
    _post_order,
    _post_quote,
)
from tests.utils.checkout_reminders import left_checkout, set_reminder_hours
from tests.utils.concurrency import in_thread
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import switch_store_settings
from user.factories import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user, compile_user_data

pytestmark = pytest.mark.django_db

URL = "/api/v1/cart/checkout-reminder"
ADDRESS = "guest@example.com"
SENTENCE = "Send me news, offers and a reminder about my cart by email."
SHOP = "https://shop.example"
SECONDS = 30


@pytest.fixture(autouse=True)
def steps(settings):
    settings.NUXT_BASE_URL = SHOP
    set_reminder_hours(1, 24)
    mail.outbox.clear()


@pytest.fixture
def cart():
    return Cart.objects.create()


@pytest.fixture
def switch_reminders_off():
    """Turn the reminder off on the store's emails page. A real store row is
    bound: the switches are cached per its generation."""
    tenant = store_tenant("reminder_store", default_locale="en")
    previous = bind_store_tenant(tenant)
    staff = store_staff(tenant, is_superuser=True)

    def switch_off() -> None:
        set_switch(staff, REMINDER_EMAIL, enabled=False)
        # The next request or task reads the store anew.
        tenant.refresh_from_db()

    yield switch_off
    unbind_store_tenant(previous)


def tick(cart: Cart, client: APIClient | None = None, **changes):
    return (client or APIClient()).post(
        URL,
        {
            "email": ADDRESS,
            "consent": True,
            "consentText": SENTENCE,
            **changes,
        },
        format="json",
        HTTP_X_CART_ID=str(cart.uuid),
        HTTP_X_LANGUAGE="en",
    )


def untick(cart: Cart, client: APIClient | None = None):
    return (client or APIClient()).delete(URL, HTTP_X_CART_ID=str(cart.uuid))


def leave(cart: Cart, *, hours_ago: float = 2, **changes) -> CheckoutVisit:
    """The guest ticks the box and leaves."""
    assert tick(cart, **changes).status_code == 204
    return left_checkout(cart, hours_ago=hours_ago)


def run() -> int:
    before = len(mail.outbox)
    sent = send_checkout_abandonment_emails.run()
    assert len(mail.outbox) - before == sent
    return sent


def later(visit: CheckoutVisit, **delta) -> None:
    visit.refresh_from_db()
    passed = timedelta(**delta)
    CheckoutVisit.objects.filter(pk=visit.pk).update(
        checkout_at=visit.checkout_at - passed,
        last_sent_at=visit.last_sent_at and visit.last_sent_at - passed,
    )
    for entry in EmailLog.objects.exclude(sent_at=None):
        EmailLog.objects.filter(pk=entry.pk).update(
            sent_at=entry.sent_at - passed
        )


class TestTheBox:
    def test_a_tick_keeps_the_address_the_sentence_and_the_time(self, cart):
        before = timezone.now()

        response = tick(cart)

        assert (response.status_code, response.content) == (204, b"")
        visit = CheckoutVisit.objects.get()
        assert visit.cart_id == cart.pk
        assert (visit.email, visit.language, visit.consent_text) == (
            ADDRESS,
            "en",
            SENTENCE,
        )
        assert before <= visit.consented_at <= timezone.now()
        assert before <= visit.checkout_at <= timezone.now()

    @pytest.mark.parametrize(
        ("change", "field"),
        [
            ({"consent": False}, "consent"),
            ({"consentText": ""}, "consentText"),
            ({"email": "no-address"}, "email"),
        ],
    )
    def test_without_the_tick_nothing_is_kept(self, cart, change, field):
        response = tick(cart, **change)

        assert response.status_code == 400
        assert field in response.json()
        assert not CheckoutVisit.objects.exists()

    def test_a_guest_who_does_not_tick_leaves_nothing(self):
        checkout = _checkout(user=False)
        assert _post_quote(checkout, **_choices(checkout)).status_code == 200

        assert not CheckoutVisit.objects.exists()

    def test_a_corrected_address_replaces_the_first(self, cart):
        tick(cart, email="typo@example.com")
        tick(cart)

        assert CheckoutVisit.objects.get().email == ADDRESS

    def test_unticking_deletes_it(self, cart):
        tick(cart)

        assert untick(cart).status_code == 204
        assert not CheckoutVisit.objects.exists()
        assert untick(cart).status_code == 204

    def test_a_signed_in_shopper_is_refused(self):
        user = UserAccountFactory(num_addresses=0)
        cart = CartFactory(user=user, num_cart_items=0)
        visit = left_checkout(cart)
        client = APIClient()
        client.force_authenticate(user=user)

        for response in (tick(cart, client), untick(cart, client)):
            assert response.status_code == 400
            assert response.json()["code"] == "guest_cart_required"
        visit.refresh_from_db()
        assert visit.email == ""

    @pytest.mark.parametrize("act", [tick, untick])
    def test_an_accounts_cart_cannot_be_named(self, act):
        """The uuid of an account's cart is in the link of its reminder."""
        cart = CartFactory(
            user=UserAccountFactory(num_addresses=0), num_cart_items=0
        )
        left_checkout(cart)

        response = act(cart)

        assert response.status_code == 404
        assert response.json()["code"] == "cart_not_found"
        assert CheckoutVisit.objects.get().email == ""

    def test_no_cart_is_created(self):
        response = APIClient().post(
            URL,
            {"email": ADDRESS, "consent": True, "consentText": SENTENCE},
            format="json",
        )
        assert response.status_code == 404
        assert not Cart.objects.exists()

    def test_the_answer_never_tells_who_opted_out(self, cart):
        optout.opt_out(ADDRESS, REMINDER_EMAIL, source=EmailOptOut.Source.LINK)

        response = tick(cart)

        assert (response.status_code, response.content) == (204, b"")
        assert not CheckoutVisit.objects.exists()
        assert EmailOptOut.objects.exists(), "a tick lifted it"

    def test_nothing_is_kept_when_the_store_sends_no_reminder(
        self, cart, switch_reminders_off
    ):
        tick(cart)
        set_reminder_hours()
        assert tick(cart).status_code == 204
        assert not CheckoutVisit.objects.exists()

        set_reminder_hours(1)
        switch_reminders_off()
        assert tick(cart).status_code == 204
        assert not CheckoutVisit.objects.exists()

    def test_it_is_refused_where_the_store_takes_no_orders(self, cart):
        switch_store_settings(CART_ENABLED=False)
        assert tick(cart).status_code == 404
        assert not CheckoutVisit.objects.exists()


class TestTheReminders:
    def test_both_steps_go_out_and_then_the_address_is_gone(self, cart):
        visit = leave(cart)
        assert run() == 1
        assert mail.outbox[-1].to == [ADDRESS]
        assert run() == 0

        later(visit, hours=23)
        assert run() == 1
        assert not CheckoutVisit.objects.exists()
        assert Cart.objects.filter(pk=cart.pk).exists()

    def test_a_guest_who_took_the_consent_back_gets_none(self, cart):
        leave(cart)
        untick(cart)
        assert run() == 0

    def test_a_later_quote_moves_the_clock(self):
        checkout = _checkout(user=False)
        leave(checkout.cart)

        _post_quote(checkout, **_choices(checkout))

        assert run() == 0
        assert CheckoutVisit.objects.get().email == ADDRESS

    def test_an_order_deletes_the_address(self):
        checkout = _checkout(user=False)
        leave(checkout.cart)

        response = _post_order(checkout)

        assert response.status_code == 201, response.content
        assert not CheckoutVisit.objects.exists()

    def test_an_order_on_another_cart_deletes_it_too(self, cart):
        leave(cart)
        OrderFactory(num_order_items=0, user=None, email=ADDRESS)
        mail.outbox.clear()

        assert run() == 0
        assert not CheckoutVisit.objects.exists()

    def test_a_store_without_accounts_reminds_its_guests(self, cart):
        switch_store_settings(CUSTOMER_ACCOUNTS_ENABLED=False)
        leave(cart)
        assert run() == 1

    def test_a_switched_off_reminder_deletes_the_address(
        self, cart, switch_reminders_off
    ):
        leave(cart)
        switch_reminders_off()

        assert run() == 0
        assert not CheckoutVisit.objects.exists()

    def test_one_address_is_reminded_of_one_cart_a_day(self, cart):
        """Whoever types an address into many carts cannot flood it."""
        leave(cart, hours_ago=3)
        leave(Cart.objects.create(), hours_ago=2, email=ADDRESS.upper())

        assert run() == 1
        assert run() == 0

    def test_the_purge_deletes_an_address_nothing_was_sent_to(
        self, cart, settings
    ):
        settings.CHECKOUT_REMINDER_CATCH_UP_HOURS = 1
        leave(cart, hours_ago=24.9)
        assert purge_ended_checkout_visits.run() == {"deleted": 0}

        later(CheckoutVisit.objects.get(), minutes=12)
        assert purge_ended_checkout_visits.run() == {"deleted": 1}

    def test_the_one_click_unsubscribe_ends_them(self, cart):
        visit = leave(cart)
        run()
        header = mail.outbox[-1].extra_headers["List-Unsubscribe"]
        token = re.search(r"/unsubscribe/([^>]+)>", header).group(1)

        assert (
            APIClient()
            .post(
                f"/api/v1/emails/unsubscribe/{token}",
                data="List-Unsubscribe=One-Click",
                content_type="application/x-www-form-urlencoded",
            )
            .status_code
            == 200
        )
        later(visit, hours=23)

        assert run() == 0
        assert not CheckoutVisit.objects.exists()

    def test_signing_in_moves_the_cart_and_drops_the_address(self, cart):
        leave(cart)
        client = APIClient()
        client.force_authenticate(user=UserAccountFactory(num_addresses=0))

        client.get("/api/v1/cart", HTTP_X_CART_ID=str(cart.uuid))

        assert not CheckoutVisit.objects.exists()
        assert run() == 0


class TestTheLink:
    def _links(self) -> list[str]:
        return re.findall(rf"{SHOP}\S+", mail.outbox[-1].body)

    def test_it_is_in_the_guests_language_and_needs_no_account(self, cart):
        leave(cart)
        run()

        restore, unsubscribe = [
            link for link in self._links() if link.count("/") > 3
        ]
        assert restore == f"{SHOP}/en/cart/restore/{cart.uuid}"
        assert unsubscribe.startswith(f"{SHOP}/en/email/unsubscribe/")
        assert "/account/" not in mail.outbox[-1].body
        assert "/account/" not in mail.outbox[-1].alternatives[0].content

    def test_its_uuid_opens_that_guests_cart(self, cart):
        leave(cart)

        opened = APIClient().get("/api/v1/cart", HTTP_X_CART_ID=str(cart.uuid))

        assert opened.json()["uuid"] == str(cart.uuid)
        assert len(opened.json()["items"]) == 1
        assert ADDRESS not in opened.content.decode()

    def test_an_accounts_uuid_opens_nothing_for_anybody_else(self):
        theirs = CartFactory(
            user=UserAccountFactory(num_addresses=0), num_cart_items=0
        )
        left_checkout(theirs)
        other = APIClient()
        other.force_authenticate(user=UserAccountFactory(num_addresses=0))

        for client in (APIClient(), other):
            opened = client.get("/api/v1/cart", HTTP_X_CART_ID=str(theirs.uuid))
            assert opened.json()["uuid"] != str(theirs.uuid)
            assert opened.json()["items"] == []


@pytest.mark.django_db(transaction=True)
def test_a_tick_that_races_the_order_keeps_nothing(cart):
    """It waits for the order, which took the cart."""
    kept: list[bool] = []
    failures: list[BaseException] = []

    with transaction.atomic():
        Cart.objects.select_for_update().get(pk=cart.pk)
        ticking = in_thread(
            lambda: kept.append(
                checkout_reminder.remind_guest(
                    cart, email=ADDRESS, consent_text=SENTENCE, language="en"
                )
            ),
            failures,
        )
        assert ticking.blocked_within(SECONDS)
        Cart.objects.filter(pk=cart.pk).delete()
    ticking.finish(SECONDS)

    assert failures == []
    assert kept == [False]
    assert not CheckoutVisit.objects.exists()


class TestTheGuestsRights:
    @pytest.fixture
    def subject(self):
        user = UserAccountFactory(num_addresses=0, email=ADDRESS)
        EmailAddress.objects.update_or_create(
            user=user, email=ADDRESS, defaults={"verified": True}
        )
        return user

    def test_the_export_holds_what_was_agreed(self, cart, subject):
        tick(cart, email=ADDRESS.upper())

        [exported] = compile_user_data(subject)["checkout_visits"]

        assert exported["email"] == ADDRESS.upper()
        assert exported["consent_text"] == SENTENCE

    def test_erasure_deletes_it(self, cart, subject):
        tick(cart)
        stranger = Cart.objects.create()
        tick(stranger, email="stranger@example.com")

        counts = anonymise_and_delete_user(subject)

        assert counts["checkout_visits"] == 1
        assert [v.cart_id for v in CheckoutVisit.objects.all()] == [stranger.pk]
