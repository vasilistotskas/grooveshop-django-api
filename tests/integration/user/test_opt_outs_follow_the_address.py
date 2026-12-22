"""What a person refused goes along when their address is corrected or
changed (``user.models.address_owner``): everything when they proved the new
one, and otherwise the refusal the order or the account recorded itself. Rows
are added to the new address, none is lifted, and the old address keeps its
own.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django_tenants.utils import schema_context
from rest_framework import status
from rest_framework.test import APIClient

from cart.models.cart import Cart
from cart.models.checkout_visit import CheckoutVisit
from emails import optout
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    EmailOptOut,
)
from emails.recipients import Recipient
from emails.registry import registry
from tests.utils.admin_forms import submit_change_page
from tests.utils.concurrency import Worker, in_thread
from tests.utils.emails import open_email_gates  # noqa: F401
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.voucher_states import order_with_voucher
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.services.subscription import carry_opt_outs, set_marketing_preferences

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("open_email_gates"),
]

#: Seconds a call on its own connection has to wait for a lock, or to end.
WAIT = 10

TYPED = "marai@example.com"
RIGHT = "maria@example.com"
PASSWORD = "S3cure-pass-phrase!"
REVIEW = "order.review_request"
REMINDER = "cart.checkout_abandoned"
RESTOCK = "product.restock_alert"
Source = EmailOptOut.Source


def _call(view: str, body: dict, token=None):
    headers = {"HTTP_X_SESSION_TOKEN": token} if token else {}
    return Client().post(
        reverse(f"headless:app:account:{view}"),
        data=json.dumps(body),
        content_type="application/json",
        **headers,
    )


def _code_to(address: str) -> str:
    [message] = [m for m in mail.outbox if m.to == [address]]
    [code] = [p for p in message.body.split() if p.isdigit() and len(p) == 6]
    mail.outbox.clear()
    return code


def _refuse(address: str, type_key: str, source, *except_types: str):
    return EmailOptOut.objects.create(
        address_hash=optout.address_hash(address),
        type_key=type_key,
        source=source,
        except_types=list(except_types),
    )


def rows(address: str) -> list[tuple[str, str, list[str]]]:
    return list(
        EmailOptOut.objects.filter(address_hash=optout.address_hash(address))
        .order_by("type_key")
        .values_list("type_key", "source", "except_types")
    )


REFUSED = [(MARKETING_WITHOUT_CONSENT, Source.SIGNUP, [])]


class TestTheSignUpAddressIsCorrected:
    def _sign_up(self, **extra) -> str:
        signed_up = _call(
            "signup",
            {"email": TYPED, "password": PASSWORD, **extra},
        )
        assert signed_up.status_code == status.HTTP_401_UNAUTHORIZED, (
            signed_up.json()
        )
        mail.outbox.clear()
        return signed_up.json()["meta"]["session_token"]

    def test_the_refusal_holds_for_the_corrected_address(self):
        session = self._sign_up(marketing_opt_out=True)

        corrected = _call("manage_email", {"email": RIGHT}, token=session)

        assert corrected.status_code == status.HTTP_200_OK, corrected.json()
        assert rows(RIGHT) == REFUSED
        verified = _call(
            "verify_email",
            {"key": _code_to(RIGHT)},
            token=session,
        )
        assert verified.status_code == status.HTTP_200_OK, verified.json()
        assert UserAccount.objects.get().email == RIGHT
        assert rows(RIGHT) == REFUSED
        assert rows(TYPED) == REFUSED

    def test_a_sign_up_that_refused_nothing_leaves_nothing(self):
        session = self._sign_up()

        corrected = _call("manage_email", {"email": RIGHT}, token=session)

        assert corrected.status_code == status.HTTP_200_OK, corrected.json()
        assert UserAccount.objects.get().email == RIGHT
        assert not EmailOptOut.objects.exists()

    def test_an_address_that_has_an_account_is_left_alone(self):
        """allauth then changes nothing and answers the same."""
        owner = UserAccountFactory(email=RIGHT, num_addresses=0)
        EmailAddress.objects.create(
            user=owner, email=RIGHT, verified=True, primary=True
        )
        session = self._sign_up(marketing_opt_out=True)

        corrected = _call("manage_email", {"email": RIGHT}, token=session)

        assert corrected.status_code == status.HTTP_200_OK, corrected.json()
        assert rows(RIGHT) == []
        assert rows(TYPED) == REFUSED


#: The rows an address can hold that another mailbox must never learn of:
#: a consent withdrawn, an unsubscribe from everything, and a refusal of the
#: right kind that is older than the order or account being corrected.
CHOSEN_BEFORE = [
    (REVIEW, Source.ONE_CLICK),
    (EVERY_MARKETING_TYPE, Source.LINK),
    (MARKETING_WITHOUT_CONSENT, Source.CHECKOUT),
    (MARKETING_WITHOUT_CONSENT, Source.SIGNUP),
]
#: Refusals written after it that are not its own: from elsewhere, or of more
#: than the mail sent without consent, whatever source they name.
RECORDED_ELSEWHERE = [
    (REVIEW, Source.ACCOUNT),
    (EVERY_MARKETING_TYPE, Source.STAFF),
    (MARKETING_WITHOUT_CONSENT, Source.STAFF),
    (REVIEW, Source.CHECKOUT),
    (EVERY_MARKETING_TYPE, Source.CHECKOUT),
]


def _preferences(account: UserAccount) -> dict[str, bool]:
    client = APIClient()
    client.force_authenticate(account)
    response = client.get(reverse("user-email-preferences"))
    assert response.status_code == status.HTTP_200_OK, response.data
    return {row["key"]: row["enabled"] for row in response.data["types"]}


class TestTheAccountProvesItsNewAddress:
    @pytest.fixture(autouse=True)
    def _in_a_store(self):
        """This suite's schema is ``public``, where nobody proves an
        address."""
        previous = bind_store_tenant(
            store_tenant("address_store", default_locale="en")
        )
        yield
        unbind_store_tenant(previous)

    def test_everything_refused_goes_along(self):
        account = UserAccountFactory(
            email=TYPED, plain_password=PASSWORD, num_addresses=0
        )
        EmailAddress.objects.create(
            user=account, email=TYPED, verified=True, primary=True
        )
        _refuse(TYPED, EVERY_MARKETING_TYPE, Source.LINK, RESTOCK)
        _refuse(TYPED, REVIEW, Source.ACCOUNT)
        cache.clear()
        session = _call("login", {"email": TYPED, "password": PASSWORD}).json()[
            "meta"
        ]["session_token"]
        mail.outbox.clear()

        added = _call("manage_email", {"email": RIGHT}, token=session)
        assert added.status_code == status.HTTP_200_OK, added.json()
        assert rows(RIGHT) == []
        verified = _call(
            "verify_email", {"key": _code_to(RIGHT)}, token=session
        )

        assert verified.status_code == status.HTTP_200_OK, verified.json()
        account.refresh_from_db()
        assert account.email == RIGHT
        kept = [
            (EVERY_MARKETING_TYPE, Source.LINK, [RESTOCK]),
            (REVIEW, Source.ACCOUNT, []),
        ]
        assert rows(RIGHT) == kept
        assert rows(TYPED) == kept


class TestTheAccountsAddressIsEdited:
    """Nobody proved the new one."""

    @pytest.fixture
    def account(self):
        return UserAccountFactory(email=TYPED, num_addresses=0)

    @pytest.mark.parametrize("source", [Source.SIGNUP, Source.CHECKOUT])
    def test_by_a_superuser_its_own_refusal_goes_along(
        self, staff_client, source
    ):
        customer = UserAccount.objects.create_user(
            email=TYPED, username="maria", password=PASSWORD
        )
        _refuse(TYPED, MARKETING_WITHOUT_CONSENT, source)
        _refuse(TYPED, REVIEW, Source.ACCOUNT)

        response = submit_change_page(
            staff_client,
            reverse("admin:user_useraccount_change", args=[customer.pk]),
            email=RIGHT,
            image="",  # as a browser posts a file field nobody touched
        )

        assert response.status_code == status.HTTP_302_FOUND
        customer.refresh_from_db()
        assert customer.email == RIGHT
        assert rows(RIGHT) == [(MARKETING_WITHOUT_CONSENT, source, [])]

    @pytest.mark.parametrize(("type_key", "source"), CHOSEN_BEFORE)
    def test_nothing_the_old_mailbox_chose_before_shows(self, type_key, source):
        _refuse(TYPED, type_key, source)
        account = UserAccountFactory(email=TYPED, num_addresses=0)
        assert not all(_preferences(account).values())

        account.email = RIGHT
        account.save()

        assert rows(RIGHT) == []
        assert all(_preferences(account).values())

    @pytest.mark.parametrize(("type_key", "source"), RECORDED_ELSEWHERE)
    def test_nor_what_was_recorded_elsewhere_since(
        self, account, type_key, source
    ):
        _refuse(TYPED, type_key, source)

        account.email = RIGHT
        account.save()

        assert rows(RIGHT) == []

    def test_by_way_of_no_address(self, account):
        """allauth removes the old address before it writes the new one."""
        _refuse(TYPED, MARKETING_WITHOUT_CONSENT, Source.SIGNUP)

        for address in ("", RIGHT):
            account.email = address
            account.save(update_fields=["email"])

        assert rows(RIGHT) == REFUSED

    def test_what_was_lifted_since_stays_lifted(self, account):
        """A copy of the account read before the change, refreshed after it
        and saved, carries nothing a second time."""
        _refuse(TYPED, MARKETING_WITHOUT_CONSENT, Source.SIGNUP)
        earlier = UserAccount.objects.get(pk=account.pk)
        account.email = RIGHT
        account.save()
        set_marketing_preferences(account.pk, choices={REVIEW: True})

        earlier.refresh_from_db()
        earlier.save()

        assert rows(RIGHT) == [
            (MARKETING_WITHOUT_CONSENT, Source.SIGNUP, [REVIEW])
        ]

    @pytest.mark.parametrize(
        "read",
        [
            lambda pk: UserAccount.objects.defer("email").get(pk=pk),
            lambda pk: UserAccount.objects.only("id", "email").get(pk=pk),
            lambda pk: UserAccount.objects.get(pk=pk),
        ],
        ids=["deferred", "the others deferred", "whole"],
    )
    def test_however_the_account_was_read(self, account, read):
        """Another field read between the change and the save, refreshed or
        loaded as deferred, does not hide the change."""
        _refuse(TYPED, MARKETING_WITHOUT_CONSENT, Source.SIGNUP)
        copy = read(account.pk)

        copy.email = RIGHT
        copy.refresh_from_db(fields=["first_name"])
        copy.save(update_fields=["email"])

        assert rows(RIGHT) == REFUSED

    @pytest.mark.django_db(transaction=True)
    def test_two_saves_at_once_each_leave_the_address_they_found(self):
        """Both read the first address. The second save waits for the first
        and leaves the address that one wrote, whose refusal goes along."""
        account = UserAccountFactory(email=TYPED, num_addresses=0)
        between = "between@example.com"
        schema = connection.schema_name
        failures: list[BaseException] = []
        first, second = (UserAccount.objects.get(pk=account.pk) for _ in "ab")

        def save_the_second() -> None:
            with schema_context(schema):
                second.email = RIGHT
                second.save(update_fields=["email"])

        with transaction.atomic():
            first.email = between
            first.save(update_fields=["email"])
            _refuse(between, MARKETING_WITHOUT_CONSENT, Source.CHECKOUT)
            saving = in_thread(save_the_second, failures)
            waited = saving.blocked_within(WAIT)
        saving.finish(WAIT)

        assert failures == []
        assert waited
        account.refresh_from_db()
        assert account.email == RIGHT
        assert rows(RIGHT) == [(MARKETING_WITHOUT_CONSENT, Source.CHECKOUT, [])]


class TestAnOrdersAddressIsCorrected:
    @pytest.fixture
    def order(self):
        order = order_with_voucher("acs", None, email=TYPED)
        _refuse(TYPED, MARKETING_WITHOUT_CONSENT, Source.CHECKOUT)
        return order

    def test_by_staff(self, order, staff_client):
        response = submit_change_page(
            staff_client,
            reverse("admin:order_order_change", args=[order.pk]),
            email=RIGHT,
        )

        assert response.status_code == status.HTTP_302_FOUND
        order.refresh_from_db()
        assert order.email == RIGHT
        assert rows(RIGHT) == [(MARKETING_WITHOUT_CONSENT, Source.CHECKOUT, [])]

    def _patch(self, order, **body):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(order.user)
        return client.patch(
            reverse("order-detail", args=[order.pk]), body, format="json"
        )

    def test_by_the_buyer(self, order):
        response = self._patch(order, email=RIGHT)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert rows(RIGHT) == [(MARKETING_WITHOUT_CONSENT, Source.CHECKOUT, [])]

    @pytest.mark.parametrize(("type_key", "source"), CHOSEN_BEFORE)
    def test_a_buyer_learns_nothing_of_the_address_they_typed(
        self, type_key, source
    ):
        """An order for somebody else's address, then its email made the
        buyer's own: their preferences stay as they were."""
        _refuse(TYPED, type_key, source)
        order = order_with_voucher("acs", None, email=TYPED)
        type(order.user).objects.filter(pk=order.user.pk).update(email=RIGHT)
        order.user.refresh_from_db()

        response = self._patch(order, email=RIGHT)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert rows(RIGHT) == []
        assert all(_preferences(order.user).values())

    @pytest.mark.parametrize(
        ("type_key", "source"),
        [*RECORDED_ELSEWHERE, (MARKETING_WITHOUT_CONSENT, Source.SIGNUP)],
    )
    def test_nor_does_what_was_recorded_elsewhere_go_along(
        self, type_key, source
    ):
        order = order_with_voucher("acs", None, email=TYPED)
        _refuse(TYPED, type_key, source)

        assert self._patch(order, email=RIGHT).status_code == (
            status.HTTP_200_OK
        )

        assert rows(RIGHT) == []

    def test_a_guests_tick_at_the_new_address_stands(self, order):
        """The buyer stopped every mail, the reminder by name too. The order's
        own refusal reaches the new address and no more: the reminder its
        owner ticked the box for is still theirs, consent and visit."""
        _refuse(TYPED, EVERY_MARKETING_TYPE, Source.LINK)
        _refuse(TYPED, REMINDER, Source.ACCOUNT)
        previous = bind_store_tenant(
            store_tenant("reminder_store", default_locale="en")
        )
        try:
            visit = CheckoutVisit.objects.create(
                cart=Cart.objects.create(user=None),
                checkout_at=timezone.now(),
                email=RIGHT,
                address_hash=optout.address_hash(RIGHT),
                language="en",
            )

            order.email = RIGHT
            order.save()
        finally:
            unbind_store_tenant(previous)

        assert rows(RIGHT) == [(MARKETING_WITHOUT_CONSENT, Source.CHECKOUT, [])]
        visit.refresh_from_db()
        assert visit.email == RIGHT
        ticked = Recipient(RIGHT, "en", consented=True)
        assert not optout.is_declined_by(ticked, registry.get(REMINDER))

    def test_an_edit_that_leaves_the_address_moves_nothing(self, order):
        with patch("user.models.address_owner.carry_own_refusal") as carry:
            response = self._patch(order, customer_notes="Ring twice")

        assert response.status_code == status.HTTP_200_OK, response.data
        carry.assert_not_called()

    def test_the_address_and_the_refusals_change_together(self, order):
        with patch(
            "user.models.address_owner.carry_own_refusal",
            side_effect=RuntimeError("the database went away"),
        ):
            order.email = RIGHT
            with pytest.raises(RuntimeError):
                order.save()

        order.refresh_from_db()
        assert order.email == TYPED


class TestWhatTheNewAddressAlreadyRefused:
    def test_stands_and_a_type_either_refuses_stays_refused(self):
        _refuse(TYPED, EVERY_MARKETING_TYPE, Source.LINK, RESTOCK, REVIEW)
        _refuse(TYPED, REMINDER, Source.ACCOUNT)
        _refuse(RIGHT, EVERY_MARKETING_TYPE, Source.STAFF, REVIEW, REMINDER)
        _refuse(RIGHT, RESTOCK, Source.ONE_CLICK)

        carry_opt_outs(TYPED, RIGHT)

        assert rows(RIGHT) == [
            (EVERY_MARKETING_TYPE, Source.STAFF, [REVIEW]),
            (REMINDER, Source.ACCOUNT, []),
            (RESTOCK, Source.ONE_CLICK, []),
        ]

    def test_a_row_without_exceptions_gains_none(self):
        _refuse(TYPED, EVERY_MARKETING_TYPE, Source.LINK, RESTOCK)
        _refuse(RIGHT, EVERY_MARKETING_TYPE, Source.STAFF)

        carry_opt_outs(TYPED, RIGHT)

        assert rows(RIGHT) == [(EVERY_MARKETING_TYPE, Source.STAFF, [])]

    def test_a_carried_refusal_keeps_its_date(self):
        """Staff read when the customer refused, beside where."""
        refused = _refuse(TYPED, REVIEW, Source.LINK)
        then = timezone.now() - timedelta(days=90)
        EmailOptOut.objects.filter(pk=refused.pk).update(created_at=then)

        carry_opt_outs(TYPED, RIGHT)

        carried = EmailOptOut.objects.get(
            address_hash=optout.address_hash(RIGHT)
        )
        assert carried.created_at == then

    def test_the_same_mailbox_in_other_letters_is_no_change(self):
        _refuse(TYPED, REVIEW, Source.LINK)

        carry_opt_outs(TYPED, TYPED.upper())

        assert EmailOptOut.objects.count() == 1

    @pytest.mark.django_db(transaction=True)
    def test_two_that_move_to_one_address_take_turns(self):
        """Their rows were written in opposite orders. Each waits for the
        other's at most, never both."""
        others = "other@example.com"
        for address, keys in (
            (TYPED, (REVIEW, RESTOCK)),
            (others, (RESTOCK, REVIEW)),
        ):
            for key in keys:
                _refuse(address, key, Source.LINK)
        schema = connection.schema_name
        failures: list[BaseException] = []
        second: list[Worker] = []
        waited: list[bool] = []
        add = EmailOptOut.objects.get_or_create

        def carry_the_other() -> None:
            with schema_context(schema):
                carry_opt_outs(others, RIGHT)

        def add_then_let_the_other_start(**row):
            added = add(**row)
            if not second:
                second.append(in_thread(carry_the_other, failures))
                waited.append(second[0].blocked_within(WAIT))
            return added

        with patch.object(
            EmailOptOut.objects,
            "get_or_create",
            side_effect=add_then_let_the_other_start,
        ):
            carry_opt_outs(TYPED, RIGHT)
        second[0].finish(WAIT)

        assert failures == []
        assert waited == [True]
        assert rows(RIGHT) == [
            (REVIEW, Source.LINK, []),
            (RESTOCK, Source.LINK, []),
        ]


@pytest.fixture
def staff_client():
    user = get_user_model().objects.create_superuser(
        username="boss", email="boss@example.com", password="x"
    )
    client = Client()
    client.force_login(
        user, backend="tenant.auth_backends.PlatformStaffBackend"
    )
    return client
