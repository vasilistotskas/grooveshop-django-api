"""What a person refused goes along when their address is corrected or
changed (``user.models.address_owner``): everything when they proved the new
one, and otherwise the refusal the order or the account recorded itself, as far
as the old address still refuses. Rows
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
from django.db.models import QuerySet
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
    NEWSLETTER_BY_PURCHASES,
    EmailOptOut,
)
from emails.recipients import Recipient
from emails.registry import registry
from order.factories.order import OrderFactory
from tests.utils.admin_forms import submit_change_page
from tests.utils.concurrency import Worker, in_thread
from tests.utils.emails import open_email_gates  # noqa: F401
from tests.utils.kept_signups import enter_code
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.voucher_states import order_with_voucher
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.services.purchase_selection import set_except_types
from user.services.subscription import (
    carry_opt_outs,
    refuse_marketing_without_consent,
    set_marketing_preferences,
)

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
REFUSED_AT_CHECKOUT = [(MARKETING_WITHOUT_CONSENT, Source.CHECKOUT, [])]


class TestTheSignUpAddressIsCorrected:
    """The account is made when the code is entered, and the refusal is
    recorded with it: for the address it has then, and for no other."""

    def _corrected(self, **extra) -> None:
        signed_up = _call(
            "signup", {"email": TYPED, "password": PASSWORD, **extra}
        )
        assert signed_up.status_code == status.HTTP_401_UNAUTHORIZED, (
            signed_up.json()
        )
        session = signed_up.json()["meta"]["session_token"]
        corrected = _call("manage_email", {"email": RIGHT}, token=session)
        assert corrected.status_code == status.HTTP_200_OK, corrected.json()
        assert rows(RIGHT) == []
        assert enter_code(signed_up, RIGHT).status_code == status.HTTP_200_OK
        assert UserAccount.objects.get().email == RIGHT

    def test_the_refusal_is_the_corrected_addresss(self):
        self._corrected(marketing_opt_out=True)

        assert rows(RIGHT) == REFUSED
        assert rows(TYPED) == []

    def test_a_sign_up_that_refused_nothing_leaves_nothing(self):
        self._corrected()

        assert not EmailOptOut.objects.exists()

    @pytest.mark.parametrize(
        ("extra", "recorded"),
        [({"marketing_opt_out": True}, REFUSED), ({}, [])],
        ids=["refuses", "silent"],
    )
    def test_what_the_typed_address_refused_before_stays_its_own(
        self, extra, recorded
    ):
        _refuse(TYPED, MARKETING_WITHOUT_CONSENT, Source.CHECKOUT)

        self._corrected(**extra)

        assert rows(TYPED) == REFUSED_AT_CHECKOUT
        assert rows(RIGHT) == recorded


class TestAnUnprovenAccountCorrectsItsAddress:
    """An account from before, or made by staff, before its first sign-in."""

    @pytest.fixture
    def session(self) -> str:
        account = UserAccountFactory(
            email=TYPED, num_addresses=0, plain_password=PASSWORD
        )
        EmailAddress.objects.create(
            user=account, email=TYPED, verified=False, primary=True
        )
        refuse_marketing_without_consent(account, source=Source.SIGNUP)
        response = _call("login", {"email": TYPED, "password": PASSWORD})
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        return response.json()["meta"]["session_token"]

    def test_the_refusal_holds_for_the_corrected_address(self, session):
        corrected = _call("manage_email", {"email": RIGHT}, token=session)

        assert corrected.status_code == status.HTTP_200_OK, corrected.json()
        assert rows(RIGHT) == REFUSED
        assert rows(TYPED) == REFUSED

    def test_an_address_that_has_an_account_is_left_alone(self, session):
        """allauth then changes nothing and answers the same."""
        owner = UserAccountFactory(email=RIGHT, num_addresses=0)
        EmailAddress.objects.create(
            user=owner, email=RIGHT, verified=True, primary=True
        )

        corrected = _call("manage_email", {"email": RIGHT}, token=session)

        assert corrected.status_code == status.HTTP_200_OK, corrected.json()
        assert rows(RIGHT) == []
        assert rows(TYPED) == REFUSED


#: The rows an address can hold that another mailbox must never learn of: a
#: consent withdrawn, an unsubscribe from everything, and a refusal of the
#: right kind and source that another order or account recorded.
RECORDED_ELSEWHERE = [
    (REVIEW, Source.ONE_CLICK),
    (EVERY_MARKETING_TYPE, Source.LINK),
    (MARKETING_WITHOUT_CONSENT, Source.CHECKOUT),
    (MARKETING_WITHOUT_CONSENT, Source.SIGNUP),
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
        refuse_marketing_without_consent(customer, source=source)
        _refuse(TYPED, REVIEW, Source.ACCOUNT)
        _refuse(TYPED, EVERY_MARKETING_TYPE, Source.LINK)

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

    @pytest.mark.parametrize(("type_key", "source"), RECORDED_ELSEWHERE)
    def test_nothing_else_the_old_mailbox_refused_shows(
        self, account, type_key, source
    ):
        _refuse(TYPED, type_key, source)
        assert not all(_preferences(account).values())

        account.email = RIGHT
        account.save()

        assert rows(RIGHT) == []
        assert all(_preferences(account).values())

    def test_a_type_turned_back_on_since_stays_on(self, account):
        """What the old address still refuses goes along, and no more."""
        refuse_marketing_without_consent(account, source=Source.SIGNUP)
        set_marketing_preferences(account.pk, choices={REVIEW: True})

        account.email = RIGHT
        account.save()

        assert rows(RIGHT) == [
            (MARKETING_WITHOUT_CONSENT, Source.SIGNUP, [REVIEW])
        ]
        assert _preferences(account)[REVIEW] is True

    def test_choosing_by_purchases_turned_off_again_goes_along(self, account):
        refuse_marketing_without_consent(account, source=Source.SIGNUP)
        for enabled in (True, False):
            set_marketing_preferences(
                account.pk, choices={NEWSLETTER_BY_PURCHASES: enabled}
            )

        account.email = RIGHT
        account.save()

        assert rows(RIGHT) == [(MARKETING_WITHOUT_CONSENT, Source.SIGNUP, [])]

    def test_a_refusal_the_copy_was_read_before_goes_along(self, account):
        """Whether the account refused is read as its row is locked, and the
        copy's save leaves the account's note of it."""
        copy = UserAccount.objects.get(pk=account.pk)
        refuse_marketing_without_consent(account, source=Source.CHECKOUT)

        copy.email = RIGHT
        copy.save()

        assert rows(RIGHT) == REFUSED_AT_CHECKOUT
        account.refresh_from_db()
        assert account.recorded_marketing_refusal is True

    def test_a_copy_read_before_the_change_leaves_the_new_address(
        self, account
    ):
        copy = UserAccount.objects.get(pk=account.pk)
        account.email = RIGHT
        account.save()

        copy.first_name = "Maria"
        copy.save()

        account.refresh_from_db()
        assert (account.email, account.first_name) == (RIGHT, "Maria")

    def test_a_copy_that_names_the_old_address_takes_the_refusal_back(
        self, account
    ):
        """allauth writes the address it was asked to make the account's by
        name, also when its copy already has it. The row held another."""
        copy = UserAccount.objects.get(pk=account.pk)
        account.email = RIGHT
        account.save()
        refuse_marketing_without_consent(account, source=Source.CHECKOUT)

        copy.save(update_fields=["email"])

        account.refresh_from_db()
        assert account.email == TYPED
        assert rows(TYPED) == REFUSED_AT_CHECKOUT

    def test_a_change_rolled_back_is_written_by_the_next_save(
        self, account, committed
    ):
        refuse_marketing_without_consent(account, source=Source.SIGNUP)
        account.email = RIGHT
        with (
            committed(),
            pytest.raises(RuntimeError),
            transaction.atomic(),
        ):
            account.save()
            raise RuntimeError("the request failed")
        assert rows(RIGHT) == []

        account.save()

        assert UserAccount.objects.get().email == RIGHT
        assert rows(RIGHT) == REFUSED

    def test_an_address_removed_and_given_again_is_written(self, account):
        for address in ("", TYPED):
            account.email = address
            account.save()

        assert UserAccount.objects.get().email == TYPED

    def test_by_way_of_no_address(self, account):
        """allauth removes the old address before it writes the new one."""
        refuse_marketing_without_consent(account, source=Source.SIGNUP)

        for address in ("", RIGHT):
            account.email = address
            account.save(update_fields=["email"])

        assert rows(RIGHT) == REFUSED

    def test_what_was_lifted_since_stays_lifted(self, account):
        """A copy of the account read before the change, refreshed after it
        and saved, carries nothing a second time."""
        refuse_marketing_without_consent(account, source=Source.SIGNUP)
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
        refuse_marketing_without_consent(account, source=Source.SIGNUP)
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
            refuse_marketing_without_consent(first, source=Source.CHECKOUT)
            saving = in_thread(save_the_second, failures)
            waited = saving.blocked_within(WAIT)
        saving.finish(WAIT)

        assert failures == []
        assert waited
        account.refresh_from_db()
        assert account.email == RIGHT
        assert rows(RIGHT) == REFUSED_AT_CHECKOUT


class TestAnOrdersAddressIsCorrected:
    @pytest.fixture
    def order(self):
        order = order_with_voucher("acs", None, email=TYPED)
        refuse_marketing_without_consent(order, source=Source.CHECKOUT)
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
        assert rows(RIGHT) == REFUSED_AT_CHECKOUT

    def _patch(self, order, **body):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(order.user)
        return client.patch(
            reverse("order-detail", args=[order.pk]), body, format="json"
        )

    def test_by_the_buyer(self, order):
        response = self._patch(order, email=RIGHT)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert rows(RIGHT) == REFUSED_AT_CHECKOUT

    @pytest.mark.parametrize(("type_key", "source"), RECORDED_ELSEWHERE)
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

        assert rows(RIGHT) == REFUSED_AT_CHECKOUT
        visit.refresh_from_db()
        assert visit.email == RIGHT
        ticked = Recipient(RIGHT, "en", consented=True)
        assert not optout.is_declined_by(ticked, registry.get(REMINDER))

    def test_an_edit_that_leaves_the_address_moves_nothing(self, order):
        with patch("user.models.address_owner.carry_refusal") as carry:
            response = self._patch(order, customer_notes="Ring twice")

        assert response.status_code == status.HTTP_200_OK, response.data
        carry.assert_not_called()

    def test_an_ordinary_save_asks_the_database_nothing_more(
        self, order, django_assert_num_queries
    ):
        order = type(order).objects.get(pk=order.pk)
        for fields in (None, ["customer_notes"]):
            with django_assert_num_queries(1):
                order.save(update_fields=fields)

    def test_a_copy_read_before_the_refusal_leaves_it(self):
        order = order_with_voucher("acs", None, email=TYPED)
        copy = type(order).objects.get(pk=order.pk)
        refuse_marketing_without_consent(order, source=Source.CHECKOUT)

        copy.customer_notes = "Ring twice"
        copy.save()

        assert copy.recorded_marketing_refusal is True
        order.refresh_from_db()
        assert order.customer_notes == "Ring twice"
        order.email = RIGHT
        order.save(update_fields=["email"])
        assert rows(RIGHT) == REFUSED_AT_CHECKOUT

    def test_a_copy_of_an_order_that_is_gone_is_not_saved(self):
        """As for an account (``UserAccount.save``)."""
        order = OrderFactory(num_order_items=0)
        copy = type(order).objects.get(pk=order.pk)
        type(order)._base_manager.filter(pk=order.pk).delete()

        with pytest.raises(type(order).NotUpdated):
            copy.save()

    def test_the_address_and_the_refusals_change_together(self, order):
        with patch(
            "user.models.address_owner.carry_refusal",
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
        add = QuerySet.get_or_create

        def carry_the_other() -> None:
            with schema_context(schema):
                carry_opt_outs(others, RIGHT)

        def add_then_let_the_other_start(queryset, **row):
            added = add(queryset, **row)
            if not second:
                second.append(in_thread(carry_the_other, failures))
                waited.append(second[0].blocked_within(WAIT))
            return added

        with patch.object(
            QuerySet, "get_or_create", add_then_let_the_other_start
        ):
            carry_opt_outs(TYPED, RIGHT)
        second[0].finish(WAIT)

        assert failures == []
        assert waited == [True]
        assert rows(RIGHT) == [
            (REVIEW, Source.LINK, []),
            (RESTOCK, Source.LINK, []),
        ]

    @pytest.mark.django_db(transaction=True)
    def test_every_one_that_moves_there_narrows_what_is_let_through(self):
        """The second carry read the new address before the first one's row was
        there, and finds it as it adds its own. A third one that comes before
        it has written what it read waits for it."""
        second_leaves, third_leaves = "second@example.com", "third@example.com"
        for address, allowed in (
            (TYPED, (REVIEW, REMINDER)),
            (second_leaves, (REVIEW,)),
            (third_leaves, (REMINDER,)),
        ):
            _refuse(address, EVERY_MARKETING_TYPE, Source.LINK, *allowed)
        schema = connection.schema_name
        failures: list[BaseException] = []
        third: list[Worker] = []
        waited: list[bool] = []

        def carry(old_address: str) -> None:
            with schema_context(schema):
                carry_opt_outs(old_address, RIGHT)

        def let_the_third_come_first(row, except_types) -> None:
            if not third:
                third.append(in_thread(lambda: carry(third_leaves), failures))
                waited.append(third[0].blocked_within(WAIT))
            set_except_types(row, except_types)

        with patch(
            "user.services.subscription.set_except_types",
            side_effect=let_the_third_come_first,
        ):
            with transaction.atomic():
                carry_opt_outs(TYPED, RIGHT)
                second = in_thread(lambda: carry(second_leaves), failures)
                waited.append(second.blocked_within(WAIT))
            second.finish(WAIT)
            third[0].finish(WAIT)

        assert failures == []
        assert waited == [True, True]
        assert rows(RIGHT) == [(EVERY_MARKETING_TYPE, Source.LINK, [])]

    @pytest.mark.django_db(transaction=True)
    def test_a_refusal_of_everything_meanwhile_lets_nothing_through(self):
        _refuse(TYPED, EVERY_MARKETING_TYPE, Source.LINK, REVIEW)
        schema = connection.schema_name
        failures: list[BaseException] = []

        def refuse_everything() -> None:
            with schema_context(schema):
                optout.opt_out(
                    RIGHT, EVERY_MARKETING_TYPE, source=Source.ONE_CLICK
                )

        with transaction.atomic():
            carry_opt_outs(TYPED, RIGHT)
            refusing = in_thread(refuse_everything, failures)
            waited = refusing.blocked_within(WAIT)
        refusing.finish(WAIT)

        assert failures == []
        assert waited
        assert rows(RIGHT) == [(EVERY_MARKETING_TYPE, Source.ONE_CLICK, [])]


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
