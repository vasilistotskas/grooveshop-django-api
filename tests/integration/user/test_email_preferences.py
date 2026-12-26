"""``GET`` and ``PATCH /api/v1/user/email-preferences``: a customer reads,
declines and lifts their own marketing opt-outs."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone
from django_tenants.utils import schema_context
from rest_framework import status
from rest_framework.test import APIClient

from emails import optout
from emails.gates import FeatureGate
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    NEWSLETTER_BY_PURCHASES,
    EmailOptOut,
    EmailSwitch,
)
from emails.recipients import Recipient
from emails.registry import registry
from emails.types import Kind, MarketingBasis
from tests.utils.concurrency import in_thread
from tests.utils.emails import open_email_gates, probe  # noqa: F401
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.services.subscription import (
    lock_account,
    opt_out_of_marketing,
    refuse_marketing_without_consent,
    set_address_preferences,
    set_marketing_preferences,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("open_email_gates"),
]

RESTOCK = "product.restock_alert"
PRICE_DROP = "product.price_drop_alert"
REVIEW = "order.review_request"
REENGAGEMENT = "user.reengagement"
REMINDER = "cart.checkout_abandoned"
#: What a store sends or chooses without asking first, stated here and not
#: read off the types, so a type that changes its basis fails.
UNASKED = {REVIEW, REENGAGEMENT, REMINDER, NEWSLETTER_BY_PURCHASES}


def _marketing_keys() -> set[str]:
    """The marketing choices the account page can switch: a type sent by topic
    has no switch there, while choosing newsletters by purchases does."""
    return {
        t.key
        for t in registry.all_types()
        if t.opt_out_applies and not t.by_topic
    } | {NEWSLETTER_BY_PURCHASES}


@pytest.fixture
def user():
    return UserAccountFactory(num_addresses=0)


@pytest.fixture
def client(user):
    api = APIClient(HTTP_ACCEPT_LANGUAGE="en")
    api.force_authenticate(user)
    return api


def _url() -> str:
    return reverse("user-email-preferences")


def _state(response) -> dict[str, bool]:
    return {row["key"]: row["enabled"] for row in response.data["types"]}


def _keys(address: str) -> set[str]:
    return set(
        EmailOptOut.objects.filter(
            address_hash=optout.address_hash(address)
        ).values_list("type_key", flat=True)
    )


def _let_through(address: str) -> dict[str, list[str]]:
    """Each row of the address and the types it lets through."""
    return dict(
        EmailOptOut.objects.filter(
            address_hash=optout.address_hash(address)
        ).values_list("type_key", "except_types")
    )


def _patch(client, **choices: bool):
    return client.patch(
        _url(),
        {"types": [{"key": k, "enabled": v} for k, v in choices.items()]},
        format="json",
    )


def test_the_endpoint_needs_a_signed_in_customer():
    response = APIClient().get(_url())

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_get_lists_every_offered_marketing_type_on(client):
    response = client.get(_url())

    assert response.status_code == status.HTTP_200_OK
    assert set(_state(response)) == _marketing_keys()
    assert all(_state(response).values())
    assert all(row["title"] for row in response.data["types"])


def test_get_reflects_a_per_type_row(client, user):
    optout.opt_out(user.email, RESTOCK, source=EmailOptOut.Source.LINK)

    state = _state(client.get(_url()))

    assert state[RESTOCK] is False
    assert state[PRICE_DROP] is True


def test_get_reflects_the_every_type_row(client, user):
    optout.opt_out(
        user.email, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.ONE_CLICK
    )

    assert not any(_state(client.get(_url())).values())


def test_get_hides_a_type_whose_gate_is_closed(client):
    with patch.object(FeatureGate, "is_open", return_value=False):
        state = _state(client.get(_url()))

    assert RESTOCK not in state
    assert PRICE_DROP not in state


def test_get_hides_a_type_the_store_switched_off(client):
    EmailSwitch.objects.create(type_key=RESTOCK)

    state = _state(client.get(_url()))

    assert RESTOCK not in state
    assert PRICE_DROP in state


def test_declining_records_a_per_type_row(client, user):
    response = _patch(client, **{RESTOCK: False})

    assert response.status_code == status.HTTP_200_OK
    assert _state(response)[RESTOCK] is False
    assert _keys(user.email) == {RESTOCK}
    assert EmailOptOut.objects.get().source == EmailOptOut.Source.ACCOUNT


def test_enabling_under_the_every_type_row_keeps_the_others_off(client, user):
    opt_out_of_marketing(
        optout.address_hash(user.email),
        account_pk=user.pk,
        source=EmailOptOut.Source.ONE_CLICK,
    )

    response = _patch(client, **{RESTOCK: True})

    state = _state(response)
    assert state[RESTOCK] is True
    assert not any(v for k, v in state.items() if k != RESTOCK)
    assert _let_through(user.email) == {EVERY_MARKETING_TYPE: [RESTOCK]}
    assert EmailOptOut.objects.get().source == EmailOptOut.Source.ONE_CLICK
    user.refresh_from_db()
    assert user.marketing_opted_out_at is not None, "the others are off"


@pytest.mark.parametrize(
    "scope", [EVERY_MARKETING_TYPE, MARKETING_WITHOUT_CONSENT]
)
def test_a_type_added_after_one_came_back_is_refused(
    client, user, monkeypatch, scope
):
    optout.opt_out(user.email, scope, source=EmailOptOut.Source.LINK)
    _patch(client, **{REVIEW: True})

    later = probe(
        "added.later",
        kind=Kind.MARKETING,
        basis=MarketingBasis.EXISTING_CUSTOMER,
    )
    types = registry.all_types()
    monkeypatch.setattr(registry, "all_types", lambda: (*types, later))

    state = _state(client.get(_url()))
    assert state[REVIEW] is True
    assert state[later.key] is False
    assert optout.is_opted_out(user.email, later) is True


def test_a_type_that_came_back_can_be_turned_off_again(client, user):
    optout.opt_out(
        user.email, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK
    )
    _patch(client, **{RESTOCK: True, REVIEW: True})

    response = _patch(client, **{RESTOCK: False})

    assert _state(response)[RESTOCK] is False
    assert _state(response)[REVIEW] is True
    assert _let_through(user.email) == {EVERY_MARKETING_TYPE: [REVIEW]}


def test_rows_split_before_still_stop_their_types(client, user):
    """Lifting one type of ``*`` used to write a row per other type."""
    for key in _marketing_keys() - {RESTOCK}:
        optout.opt_out(user.email, key, source=EmailOptOut.Source.ONE_CLICK)

    before = _state(client.get(_url()))
    after = _state(_patch(client, **{REVIEW: True}))

    assert [k for k, on in before.items() if on] == [RESTOCK]
    assert {k for k, on in after.items() if on} == {RESTOCK, REVIEW}
    assert _keys(user.email) == _marketing_keys() - {RESTOCK, REVIEW}


@pytest.mark.django_db(transaction=True)
def test_a_refusal_waits_for_a_choice_being_saved_and_covers_it():
    """The refusal comes while a type is being let through: it is the later
    choice, so it is judged on the row that choice leaves."""
    address = "maria@example.com"
    schema = connection.schema_name
    failures: list[BaseException] = []
    optout.opt_out(
        address, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK
    )

    def refuse_everything() -> None:
        with schema_context(schema):
            optout.opt_out(
                address, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.STAFF
            )

    with transaction.atomic():
        set_address_preferences(address, choices={RESTOCK: True})
        refusal = in_thread(refuse_everything, failures)
        waited = refusal.blocked_within(10)
    refusal.finish(10)

    assert failures == []
    assert waited
    assert _let_through(address) == {EVERY_MARKETING_TYPE: []}


@pytest.mark.django_db(transaction=True)
def test_an_unsubscribe_takes_the_account_before_its_opt_outs():
    """As the preferences do, so an unsubscribe from everything beside a
    choice being saved waits for it, and neither waits for ever."""
    user = UserAccountFactory(num_addresses=0)
    schema = connection.schema_name
    failures: list[BaseException] = []
    recorded: list[bool] = []
    optout.opt_out(
        user.email, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK
    )

    def unsubscribe() -> None:
        with schema_context(schema):
            recorded.append(
                opt_out_of_marketing(
                    optout.address_hash(user.email),
                    account_pk=user.pk,
                    source=EmailOptOut.Source.ONE_CLICK,
                )
            )

    with transaction.atomic():
        lock_account(user.pk)
        unsubscribing = in_thread(unsubscribe, failures)
        waited = unsubscribing.blocked_within(10)
        set_marketing_preferences(user.pk, choices={RESTOCK: True})
    unsubscribing.finish(10)

    assert failures == []
    assert waited
    assert recorded == [True]
    assert _let_through(user.email) == {EVERY_MARKETING_TYPE: []}


def test_a_choice_is_saved_for_the_address_the_account_has_now(client, user):
    """It changed after the request read its customer."""
    before = user.email
    UserAccount.objects.filter(pk=user.pk).update(email="now@example.com")

    response = _patch(client, **{RESTOCK: False})

    assert response.status_code == status.HTTP_200_OK
    assert _state(response)[RESTOCK] is False
    assert _keys("now@example.com") == {RESTOCK}
    assert _keys(before) == set()


@pytest.mark.django_db(transaction=True)
def test_a_choice_waits_for_the_address_being_changed():
    user = UserAccountFactory(email="old@example.com", num_addresses=0)
    schema = connection.schema_name
    failures: list[BaseException] = []

    def decline() -> None:
        with schema_context(schema):
            set_marketing_preferences(user.pk, choices={RESTOCK: False})

    with transaction.atomic():
        user.email = "now@example.com"
        user.save(update_fields=["email"])
        declining = in_thread(decline, failures)
        waited = declining.blocked_within(10)
    declining.finish(10)

    assert failures == []
    assert waited
    assert _keys("now@example.com") == {RESTOCK}
    assert _keys("old@example.com") == set()


@pytest.mark.django_db(transaction=True)
def test_an_inbox_that_confirms_leaves_an_account_that_moved_away():
    """The account gives the address up while its inbox accepts a mail: the
    opt-out of that address is lifted, the account's flag is not."""
    user = UserAccountFactory(email="old@example.com", num_addresses=0)
    UserAccount.objects.filter(pk=user.pk).update(
        marketing_opted_out_at=timezone.now()
    )
    optout.opt_out(user.email, RESTOCK, source=EmailOptOut.Source.LINK)
    schema = connection.schema_name
    failures: list[BaseException] = []

    def confirm() -> None:
        with schema_context(schema):
            set_address_preferences("old@example.com", choices={RESTOCK: True})

    with transaction.atomic():
        user.email = "now@example.com"
        user.save(update_fields=["email"])
        confirming = in_thread(confirm, failures)
        waited = confirming.blocked_within(10)
    confirming.finish(10)

    assert failures == []
    assert waited
    assert _keys("old@example.com") == set()
    user.refresh_from_db()
    assert user.marketing_opted_out_at is not None


def test_an_inbox_that_confirms_keeps_its_account_in_step(user):
    """Nothing is declined any more: the account's flag goes too."""
    opt_out_of_marketing(
        optout.address_hash(user.email),
        account_pk=user.pk,
        source=EmailOptOut.Source.LINK,
    )

    set_address_preferences(
        user.email.upper(), choices=dict.fromkeys(_marketing_keys(), True)
    )

    user.refresh_from_db()
    assert user.marketing_opted_out_at is None


def test_a_refusal_for_two_addresses_takes_them_in_one_order():
    """Two orders naming the same two addresses, each its own way round,
    would otherwise wait for each other for ever."""
    taken = []
    one, other = (
        UserAccountFactory(email=address, num_addresses=0)
        for address in ("a@x.gr", "b@x.gr")
    )
    with patch.object(
        optout, "opt_out_hashed", side_effect=lambda h, *a, **k: taken.append(h)
    ):
        for pair in ((one, other), (other, one)):
            refuse_marketing_without_consent(
                *pair, source=EmailOptOut.Source.CHECKOUT
            )

    assert taken[:2] == taken[2:]
    assert len(set(taken)) == 2


def test_unsubscribing_from_everything_again_is_a_new_choice(client, user):
    optout.opt_out(
        user.email, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.ACCOUNT
    )
    _patch(client, **{RESTOCK: True})
    first = EmailOptOut.objects.get()

    optout.opt_out(
        user.email, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK
    )

    row = EmailOptOut.objects.get()
    assert not any(_state(client.get(_url())).values())
    assert (row.source, row.except_types) == (EmailOptOut.Source.LINK, [])
    assert row.created_at > first.created_at


def test_enabling_every_type_in_one_request_clears_the_flag(client, user):
    opt_out_of_marketing(
        optout.address_hash(user.email),
        account_pk=user.pk,
        source=EmailOptOut.Source.LINK,
    )

    response = _patch(client, **dict.fromkeys(_marketing_keys(), True))

    assert all(_state(response).values())
    assert _let_through(user.email) == {
        EVERY_MARKETING_TYPE: sorted(_marketing_keys())
    }
    user.refresh_from_db()
    assert user.marketing_opted_out_at is None


def test_enabling_the_last_type_clears_the_flag(client, user):
    opt_out_of_marketing(
        optout.address_hash(user.email),
        account_pk=user.pk,
        source=EmailOptOut.Source.LINK,
    )
    _patch(client, **dict.fromkeys(_marketing_keys() - {RESTOCK}, True))
    user.refresh_from_db()
    assert user.marketing_opted_out_at is not None

    _patch(client, **{RESTOCK: True})

    user.refresh_from_db()
    assert user.marketing_opted_out_at is None


class TestAfterRefusingMailSentWithoutConsent:
    @pytest.fixture(autouse=True)
    def _refused(self, user):
        refuse_marketing_without_consent(
            user, source=EmailOptOut.Source.CHECKOUT
        )

    def test_the_page_shows_those_types_off_and_the_asked_for_on(self, client):
        state = _state(client.get(_url()))

        assert {k for k, enabled in state.items() if not enabled} == UNASKED

    def test_one_can_be_turned_back_on_without_the_others(self, client, user):
        response = _patch(client, **{REVIEW: True})

        state = _state(response)
        assert {k for k, enabled in state.items() if not enabled} == (
            UNASKED - {REVIEW}
        )
        assert _let_through(user.email) == {MARKETING_WITHOUT_CONSENT: [REVIEW]}
        assert EmailOptOut.objects.get().source == EmailOptOut.Source.CHECKOUT

    def test_declining_one_of_them_withdraws_a_consent_to_it_too(
        self, client, user
    ):
        """A guest's tick for the reminder outlives the refusal of what they
        did not ask for, never an explicit "off"."""
        guest = Recipient(user.email, "en", consented=True)
        reminder = registry.get(REMINDER)
        assert optout.is_declined_by(guest, reminder) is False

        _patch(client, **{REMINDER: False})

        assert optout.is_declined_by(guest, reminder) is True
        assert _keys(user.email) == {MARKETING_WITHOUT_CONSENT, REMINDER}

    def test_one_turned_off_again_leaves_the_exceptions(self, client, user):
        _patch(client, **{REVIEW: True, REMINDER: True})

        response = _patch(client, **{REMINDER: False})

        assert _state(response)[REMINDER] is False
        assert _let_through(user.email) == {
            MARKETING_WITHOUT_CONSENT: [REVIEW],
            REMINDER: [],
        }

    def test_declining_mail_they_asked_for_is_recorded(self, client, user):
        _patch(client, **{RESTOCK: False})

        assert _keys(user.email) == {MARKETING_WITHOUT_CONSENT, RESTOCK}

    def test_accepting_mail_they_asked_for_leaves_the_refusal(
        self, client, user
    ):
        _patch(client, **{RESTOCK: False})
        _patch(client, **{RESTOCK: True})

        assert _keys(user.email) == {MARKETING_WITHOUT_CONSENT}

    @pytest.mark.parametrize("key", [REVIEW, RESTOCK])
    def test_under_the_every_type_row_too_only_the_one_comes_back(
        self, client, user, key
    ):
        """Both rows, and a row of a type's own: one type is let through and
        every other choice stands."""
        optout.opt_out(user.email, PRICE_DROP, source=EmailOptOut.Source.LINK)
        opt_out_of_marketing(
            optout.address_hash(user.email),
            account_pk=user.pk,
            source=EmailOptOut.Source.LINK,
        )

        response = _patch(client, **{key: True})

        assert response.status_code == status.HTTP_200_OK
        assert [k for k, on in _state(response).items() if on] == [key]

    def test_refusing_again_turns_them_all_off_again(self, client, user):
        _patch(client, **{REVIEW: True})

        refuse_marketing_without_consent(
            user, source=EmailOptOut.Source.CHECKOUT
        )

        state = _state(client.get(_url()))
        assert {k for k, enabled in state.items() if not enabled} == UNASKED

    def test_the_account_flag_is_not_set(self, user):
        """It means every marketing email."""
        user.refresh_from_db()
        assert user.marketing_opted_out_at is None


def test_declining_under_the_every_type_row_adds_nothing(client, user):
    optout.opt_out(
        user.email, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK
    )

    _patch(client, **{RESTOCK: False})

    assert _keys(user.email) == {EVERY_MARKETING_TYPE}


def test_a_lifted_opt_out_can_be_recorded_again_by_staff(client, user):
    opt_out_of_marketing(
        optout.address_hash(user.email),
        account_pk=user.pk,
        source=EmailOptOut.Source.LINK,
    )
    _patch(client, **dict.fromkeys(_marketing_keys(), True))

    recorded = opt_out_of_marketing(
        optout.address_hash(user.email),
        account_pk=user.pk,
        source=EmailOptOut.Source.STAFF,
    )

    assert recorded is True


def test_a_customer_changes_only_their_own_address(client, user):
    other = UserAccountFactory(num_addresses=0)
    optout.opt_out(
        other.email, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK
    )

    response = client.patch(
        _url(),
        {
            "types": [{"key": RESTOCK, "enabled": True}],
            "email": other.email,
            "address": other.email,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert _keys(other.email) == {EVERY_MARKETING_TYPE}
    assert _keys(user.email) == set()


@pytest.mark.parametrize(
    "key",
    [
        "order.shipped",
        "newsletter.confirmation",
        "no.such.type",
        EVERY_MARKETING_TYPE,
        MARKETING_WITHOUT_CONSENT,
    ],
)
def test_a_key_that_is_not_marketing_is_a_400(client, user, key):
    response = _patch(client, **{key: False})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["code"] == "unknown_email_type"
    assert _keys(user.email) == set()


def test_a_type_the_store_does_not_offer_is_a_400(client):
    EmailSwitch.objects.create(type_key=RESTOCK)

    response = _patch(client, **{RESTOCK: False})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["code"] == "unknown_email_type"


def test_a_repeated_key_is_a_400(client):
    response = client.patch(
        _url(),
        {
            "types": [
                {"key": RESTOCK, "enabled": False},
                {"key": RESTOCK, "enabled": True},
            ]
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["code"] == "duplicate_email_type"
