"""A guest is reminded only when they ticked the checkout's box (django#1092).

What is kept and when it goes, who is told what, and that the link in the
email opens that guest's cart and nobody else's.
"""

from __future__ import annotations

import re
from datetime import timedelta
from functools import partial
from unittest.mock import patch

import pytest
import requests
from allauth.account.models import EmailAddress
from django.core import mail
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from cart import checkout_reminder
from cart.checkout_reminder import GuestConsent
from cart.factories import CartFactory
from cart.models import Cart, CheckoutVisit, ReminderConsent
from cart.reminder_switch import REMINDER_EMAIL
from cart.tasks import purge_ended_checkout_visits
from cart.throttles import CheckoutReminderThrottle
from emails import optout
from emails.models import EVERY_MARKETING_TYPE, EmailLog, EmailOptOut
from emails.services import set_switch
from order.checkout.service import CheckoutService
from order.factories.order import OrderFactory
from order.tasks.periodic import send_checkout_abandonment_emails
from pay_way.factories import PayWayFactory
from tests.utils.checkout import priced
from tests.utils.checkout_quote import (
    _address,
    _checkout,
    _choices,
    _post_order,
    _post_quote,
)
from tests.utils.checkout_reminders import (
    assert_only_the_tick_is_kept,
    left_checkout,
    set_reminder_hours,
)
from tests.utils.concurrency import in_thread, race
from tests.utils.legal import checkout_acceptance
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import switch_store_settings
from user.factories import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user, compile_user_data
from user.services.subscription import set_marketing_preferences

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
def store():
    """A store of its own: this suite's schema is ``public``, where an
    opt-out is the platform's and touches no cart."""
    tenant = store_tenant("reminder_store", default_locale="en")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture
def switch_reminders_off(store):
    """Turn the reminder off on the store's emails page: the switches are
    cached per the store row's generation."""
    staff = store_staff(store, is_superuser=True)

    def switch_off() -> None:
        set_switch(staff, REMINDER_EMAIL, enabled=False)
        # The next request or task reads the store anew.
        store.refresh_from_db()

    return switch_off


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

        response = tick(cart, APIClient(headers={"user-agent": "Firefox"}))

        assert (response.status_code, response.content) == (204, b"")
        visit = CheckoutVisit.objects.get()
        assert visit.cart_id == cart.pk
        assert (visit.email, visit.language, visit.consent_text) == (
            ADDRESS,
            "en",
            SENTENCE,
        )
        assert visit.consent_user_agent == "Firefox"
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

    def test_a_tick_after_an_order_awaiting_payment_keeps_no_address(self):
        checkout = _checkout(user=False)
        CheckoutService.create_order_from_cart(
            **priced(
                legal_acceptance=checkout_acceptance(),
                cart=checkout.cart,
                shipping_address=_address(checkout),
                pay_way=PayWayFactory.create_online_payment("viva_wallet"),
            )
        )
        assert Cart.objects.filter(pk=checkout.cart.pk).exists()

        assert tick(checkout.cart).status_code == 204
        assert_only_the_tick_is_kept(checkout.cart)

    def test_a_visitor_can_tick_a_few_times_a_minute(self, cart):
        with patch.object(
            CheckoutReminderThrottle, "rate", "2/minute", create=True
        ):
            answers = [tick(cart).status_code for _ in range(3)]
            assert answers == [204, 204, 429]
            other = Cart.objects.create()
            assert tick(other).status_code == 429, "a new cart lifted it"

    def test_the_rate_is_the_newsletter_forms(self):
        assert CheckoutReminderThrottle.scope == "checkout_reminder"
        assert CheckoutReminderThrottle.fail_closed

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
        assert_only_the_tick_is_kept(cart)
        assert EmailOptOut.objects.exists(), "a tick lifted it"

    def test_no_address_is_kept_when_the_store_sends_no_reminder(
        self, cart, switch_reminders_off
    ):
        tick(cart)
        set_reminder_hours()
        assert tick(cart).status_code == 204
        assert_only_the_tick_is_kept(cart)

        set_reminder_hours(1)
        switch_reminders_off()
        assert tick(cart).status_code == 204
        assert_only_the_tick_is_kept(cart)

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
        assert_only_the_tick_is_kept(cart)
        later(visit, hours=23)
        assert run() == 0

    def test_the_proof_of_the_consent_stays_without_the_address(self, cart):
        visit = leave(cart)
        assert not ReminderConsent.objects.exists()
        run()
        later(visit, hours=23)
        run()

        proof = ReminderConsent.objects.get()
        assert proof.address_hash == optout.address_hash(ADDRESS)
        assert (proof.language, proof.consent_text) == ("en", SENTENCE)
        assert proof.consented_at == visit.consented_at
        assert ADDRESS not in str(ReminderConsent.objects.values())

    def test_no_proof_is_kept_when_nothing_was_sent(
        self, cart, switch_reminders_off
    ):
        leave(cart)
        switch_reminders_off()
        assert run() == 0
        assert not ReminderConsent.objects.exists()

    def test_the_proof_stays_when_an_earlier_attempt_may_have_left(
        self, cart, switch_reminders_off
    ):
        """The first answer was lost, so the email may have gone out."""
        leave(cart)
        with patch(
            "emails.transport.deliver",
            side_effect=requests.Timeout("response lost"),
        ):
            assert run() == 0
        switch_reminders_off()

        assert run() == 0

        assert_only_the_tick_is_kept(cart)
        assert ReminderConsent.objects.get().consent_text == SENTENCE

    def test_the_proof_goes_after_thirty_days_whatever_the_store_sends(
        self, cart
    ):
        leave(cart)
        run()
        set_reminder_hours()
        purge_ended_checkout_visits.run()
        proofs = ReminderConsent.objects.all()
        now = timezone.now()

        proofs.update(last_sent_at=now - timedelta(days=29, hours=23))
        assert purge_ended_checkout_visits.run()["consents"] == 0
        proofs.update(last_sent_at=now - timedelta(days=30))
        assert purge_ended_checkout_visits.run()["consents"] == 1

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
        assert_only_the_tick_is_kept(cart)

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
        assert_only_the_tick_is_kept(cart)

    def test_one_address_gets_one_sequence_in_thirty_days(self, cart):
        """Whoever types an address into many carts cannot flood it."""
        leave(cart, hours_ago=3)
        other = leave(Cart.objects.create(), email=ADDRESS.upper())

        assert run() == 1
        assert_only_the_tick_is_kept(other.cart)

        ReminderConsent.objects.update(
            last_sent_at=timezone.now() - timedelta(days=29)
        )
        again = Cart.objects.create()
        assert tick(again).status_code == 204
        assert_only_the_tick_is_kept(again)

        ReminderConsent.objects.update(
            last_sent_at=timezone.now() - timedelta(days=30)
        )
        leave(Cart.objects.create())
        assert run() == 1

    def test_a_guest_who_ticks_again_after_the_last_one_gets_none(self, cart):
        leave(cart, hours_ago=25)
        assert run() == 1

        assert tick(cart).status_code == 204
        assert_only_the_tick_is_kept(cart)

    def test_an_address_that_ordered_since_may_be_reminded_again(self, cart):
        leave(cart, hours_ago=25)
        assert run() == 1
        ReminderConsent.objects.update(
            last_sent_at=timezone.now() - timedelta(days=3)
        )
        order = OrderFactory(num_order_items=0, user=None, email=ADDRESS)
        type(order).objects.update(
            created_at=timezone.now() - timedelta(days=2)
        )
        mail.outbox.clear()

        leave(cart)
        assert run() == 1

    def test_another_address_never_inherits_a_sequence(self, cart):
        """Else one mail to an address of their own would open the later
        steps of many carts to somebody else's."""
        leave(cart)
        assert run() == 1
        before = CheckoutVisit.objects.get().sequence

        tick(cart, email="somebody@example.com")

        visit = CheckoutVisit.objects.get()
        assert visit.sequence != before
        assert (visit.last_step_hours, visit.last_sent_at) == (0, None)

    @pytest.mark.parametrize("type_key", [REMINDER_EMAIL, EVERY_MARKETING_TYPE])
    def test_an_opt_out_deletes_the_address_at_once(
        self, cart, store, type_key
    ):
        leave(cart)
        stranger = leave(Cart.objects.create(), email="other@example.com")

        optout.opt_out(ADDRESS, type_key, source=EmailOptOut.Source.LINK)

        assert_only_the_tick_is_kept(cart)
        stranger.refresh_from_db()
        assert stranger.email == "other@example.com"

    def test_an_opt_out_of_another_mail_does_not(self, cart, store):
        leave(cart)
        optout.opt_out(
            ADDRESS, "user.reengagement", source=EmailOptOut.Source.LINK
        )
        assert CheckoutVisit.objects.get().email == ADDRESS

    def test_a_choice_that_keeps_the_reminders_leaves_the_address(
        self, cart, store
    ):
        """The owner stopped everything but the reminders, ticked the box and
        then lets another mail through as well."""
        optout.opt_out(
            ADDRESS, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK
        )
        choose = partial(set_marketing_preferences, ADDRESS, account_pk=None)
        choose(choices={REMINDER_EMAIL: True})
        leave(cart)

        choose(choices={"product.restock_alert": True})
        assert CheckoutVisit.objects.get().email == ADDRESS

        choose(choices={REMINDER_EMAIL: False})
        assert_only_the_tick_is_kept(cart)

    def test_the_opt_out_and_the_deletion_are_one(self, cart, store):
        leave(cart)
        with (
            patch("cart.signals.forget_guest", side_effect=RuntimeError("no")),
            pytest.raises(RuntimeError),
        ):
            optout.opt_out(
                ADDRESS, REMINDER_EMAIL, source=EmailOptOut.Source.LINK
            )
        assert not EmailOptOut.objects.exists()

    def test_the_purge_deletes_an_address_nothing_was_sent_to(
        self, cart, settings
    ):
        settings.CHECKOUT_REMINDER_CATCH_UP_HOURS = 1
        leave(cart, hours_ago=24.9)
        assert purge_ended_checkout_visits.run()["visits"] == 0

        later(CheckoutVisit.objects.get(), minutes=12)
        assert purge_ended_checkout_visits.run()["visits"] == 1

    def test_a_tick_without_an_address_is_never_reminded(self, cart):
        optout.opt_out(ADDRESS, REMINDER_EMAIL, source=EmailOptOut.Source.LINK)
        leave(cart)
        EmailOptOut.objects.all().delete()

        assert run() == 0
        assert_only_the_tick_is_kept(cart)

        later(CheckoutVisit.objects.get(), hours=48)
        assert purge_ended_checkout_visits.run()["visits"] == 1

    def test_the_one_click_unsubscribe_ends_them(self, cart, store):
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
        assert_only_the_tick_is_kept(visit.cart)
        assert run() == 0

    def test_signing_in_moves_the_cart_and_drops_the_address(self, cart):
        leave(cart)
        client = APIClient()
        client.force_authenticate(user=UserAccountFactory(num_addresses=0))

        client.get("/api/v1/cart", HTTP_X_CART_ID=str(cart.uuid))

        assert not CheckoutVisit.objects.exists()
        assert run() == 0


class TestWhatTheEmailSays:
    def test_it_says_why_it_came(self, cart):
        leave(cart)
        run()

        why = "this address was entered at the checkout"
        assert why in mail.outbox[-1].body
        assert why in mail.outbox[-1].alternatives[0].content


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
                    cart, GuestConsent(ADDRESS, SENTENCE, "en", None, "")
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


@pytest.mark.django_db(transaction=True)
def test_two_carts_of_one_address_claimed_together_send_one(cart):
    other = Cart.objects.create()
    for each in (cart, other):
        leave(each)
    carts = iter([cart.pk, other.pk])
    now = timezone.now()

    claims, failures = race(
        lambda: checkout_reminder.claim_due_reminder(next(carts), [1], now)
    )

    assert failures == []
    assert sorted(claim is None for claim in claims) == [False, True]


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
        assert_only_the_tick_is_kept(cart)
        assert list(
            CheckoutVisit.objects.exclude(email="").values_list(
                "cart_id", flat=True
            )
        ) == [stranger.pk]

    def test_erasure_deletes_the_accounts_own_visit(self, subject):
        own = CartFactory(user=subject, num_cart_items=0)
        left_checkout(own)

        counts = anonymise_and_delete_user(subject)

        assert counts["checkout_visits"] == 1
        assert not CheckoutVisit.objects.exists()

    def test_the_proof_is_exported_and_erased_by_the_address(
        self, cart, subject
    ):
        leave(cart, hours_ago=25)
        assert run() == 1

        exported = compile_user_data(subject)
        assert exported["checkout_visits"] == []
        [proof] = exported["checkout_reminder_consents"]
        assert proof["consent_text"] == SENTENCE

        counts = anonymise_and_delete_user(subject)
        assert counts["checkout_reminder_consents"] == 1
        assert not ReminderConsent.objects.exists()
