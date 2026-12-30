"""``GET /api/v1/loyalty/referral``, the admin list, and what an account
that goes leaves behind."""

from __future__ import annotations

import json

import pytest
from django.contrib import admin
from django.urls import reverse
from django.utils import translation
from rest_framework import status
from rest_framework.test import APIClient

from loyalty import referrals
from loyalty.admin import ReferralAdmin
from loyalty.enum import ReferralRefusal, TransactionType
from loyalty.models import PointsTransaction, Referral, ReferralCode
from loyalty.tasks import process_order_points, reverse_order_points
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.factories import PaymentTransactionFactory
from order.models.order import Order
from tests.utils.referrals import (
    FRIEND_POINTS,
    REFERRER_POINTS,
    invited,
    order_of,
    referrals_on,
    shopper,
)
from tests.utils.store_settings import switch_store_settings
from user.services.gdpr import anonymise_and_delete_user, compile_user_data

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _on(db):
    referrals_on()


@pytest.fixture
def referrer(db):
    return shopper("referrer@example.com")


@pytest.fixture
def friend(db):
    return shopper("friend@example.com")


def _get(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client.get(
        reverse("loyalty:loyalty-referral"), headers={"X-Language": "en"}
    )


def test_a_shopper_gets_their_code_and_link(referrer):
    response = _get(referrer)

    assert response.status_code == status.HTTP_200_OK
    code = ReferralCode.objects.get(user=referrer).code
    body = response.json()
    assert body.pop("shareUrl").endswith(f"/account/signup?ref={code}")
    assert body == {"code": code, "rewardedFriends": 0, "pointsEarned": 0}


def test_it_says_what_the_code_earned_and_not_from_whom(referrer, friend):
    invited(friend, referrer)
    order = order_of(friend, number="12")
    process_order_points(order.id)

    body = _get(referrer).json()
    assert (body["rewardedFriends"], body["pointsEarned"]) == (
        1,
        REFERRER_POINTS,
    )
    assert set(body) == {"code", "shareUrl", "rewardedFriends", "pointsEarned"}

    client = APIClient()
    client.force_authenticate(user=referrer)
    [row] = client.get(reverse("loyalty:loyalty-transactions")).json()[
        "results"
    ]
    assert row["referenceOrder"] is None
    assert row["description"] == "Επιβράβευση σύστασης"

    Order.objects.filter(pk=order.pk).update(
        payment_status=PaymentStatus.REFUNDED
    )
    reverse_order_points(order.id)
    body = _get(referrer).json()
    assert (body["rewardedFriends"], body["pointsEarned"]) == (0, 0)


def test_points_that_did_not_come_back_are_still_earned(referrer, friend):
    switch_store_settings(LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE=False)
    invited(friend, referrer)
    order = order_of(friend, number="12")
    process_order_points(order.id)
    PointsTransaction.objects.create(
        user=referrer, points=-20, transaction_type=TransactionType.REDEEM
    )
    Order.objects.filter(pk=order.pk).update(
        payment_status=PaymentStatus.REFUNDED
    )
    reverse_order_points(order.id)

    body = _get(referrer).json()

    assert (body["rewardedFriends"], body["pointsEarned"]) == (1, 20)


def test_a_friend_who_has_not_ordered_is_not_reported(referrer, friend):
    invited(friend, referrer)

    assert _get(referrer).json()["rewardedFriends"] == 0


def test_a_visitor_is_refused(db):
    assert _get().status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.parametrize("referrers", [0, 50])
def test_off_is_a_404_that_says_so_and_makes_no_code(referrer, referrers):
    referrals_on(referrer=referrers, friend=0)

    response = _get(referrer)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "referral_off"
    assert not ReferralCode.objects.exists()


def test_no_programme_no_code(referrer):
    switch_store_settings(LOYALTY_ENABLED=False)

    assert _get(referrer).status_code == status.HTTP_404_NOT_FOUND
    assert not ReferralCode.objects.exists()


def test_the_public_settings_state_the_terms(db):
    values = APIClient().get(reverse("api-settings-public")).json()["values"]

    assert values["loyaltyReferralReferrerPoints"] == REFERRER_POINTS
    assert values["loyaltyReferralFriendPoints"] == FRIEND_POINTS
    assert values["loyaltyReferralMaxFriends"] == 20


def test_every_amount_is_off_until_a_store_sets_it(settings):
    declared = {
        entry["name"]: entry["value"]
        for entry in settings.EXTRA_SETTINGS_DEFAULTS
    }

    assert declared["LOYALTY_REFERRAL_REFERRER_POINTS"] == 0
    assert declared["LOYALTY_REFERRAL_FRIEND_POINTS"] == 0


class TestAccountsThatGo:
    def test_a_friend_leaves_nothing_of_theirs_to_the_referrer(
        self, referrer, friend
    ):
        invited(friend, referrer)
        process_order_points(order_of(friend, number="12").id)

        anonymise_and_delete_user(friend)

        referral = Referral.objects.get()
        assert (referral.friend_id, referral.referrer_id) == (None, referrer.pk)
        kept = json.dumps(compile_user_data(referrer)["loyalty"])
        assert "friend@example.com" not in kept
        assert str(friend.pk) not in {
            str(value)
            for value in PointsTransaction.objects.values_list(
                "user_id", flat=True
            )
        }

    def test_a_referrer_leaves_no_code_and_no_name(self, referrer, friend):
        invited(friend, referrer)

        anonymise_and_delete_user(referrer)

        referral = Referral.objects.get()
        assert (referral.friend_id, referral.referrer_id) == (friend.pk, None)
        assert not ReferralCode.objects.exists()

    def test_the_export_holds_the_subjects_side_alone(self, referrer, friend):
        invited(friend, referrer)
        process_order_points(order_of(friend, number="12").id)

        mine = compile_user_data(referrer)["loyalty"]
        assert mine["referral_code"] == referrals.code_for(referrer)
        assert mine["invited_by_a_friend"] is False
        assert [row["points"] for row in mine["referral_rewards"]] == [
            REFERRER_POINTS
        ]

        theirs = compile_user_data(friend)["loyalty"]
        assert theirs["referral_code"] is None
        assert theirs["invited_by_a_friend"] is True
        assert theirs["referral_rewards"] == []


class TestAdmin:
    def _row(self, referral):
        model_admin = admin.site.get_model_admin(Referral)
        assert isinstance(model_admin, ReferralAdmin)
        with translation.override("en"):
            [value, label] = model_admin.outcome(referral)
            return value, str(label), str(model_admin.refusal_reason(referral))

    def test_staff_see_why_a_reward_was_refused(self, referrer, friend):
        referral = invited(friend, referrer)
        assert self._row(referral) == (
            "waiting",
            "Waiting for the friend's first order",
            "",
        )

        order = order_of(friend, number="12")
        PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.CHARGEBACK,
            charge=PaymentTransactionFactory(order=order),
            provider_reference="dp_lost",
        )
        process_order_points(order.id)

        referral = Referral.objects.get()
        assert referral.reward.refusal == ReferralRefusal.ORDER_REFUNDED
        assert self._row(referral) == (
            "refused",
            "Not paid",
            "The order was refunded or charged back",
        )

    def test_staff_see_a_reward_paid_then_taken_back(self, referrer, friend):
        invited(friend, referrer)
        order = order_of(friend, number="12")
        process_order_points(order.id)
        assert self._row(Referral.objects.get()) == ("paid", "Paid", "")

        Order.objects.filter(pk=order.pk).update(
            payment_status=PaymentStatus.REFUNDED
        )
        reverse_order_points(order.id)

        assert self._row(Referral.objects.get())[0] == "taken_back"
