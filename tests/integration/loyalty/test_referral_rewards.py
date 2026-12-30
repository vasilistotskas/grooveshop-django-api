"""Referral rewards: who is paid, once, and who is refused and why.

The reward runs through the task an order's completion queues
(``process_order_points``) and comes back through the one a full refund
queues (``reverse_order_points``).
"""

from __future__ import annotations

import threading
from datetime import timedelta
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.db import IntegrityError, transaction
from django.utils import timezone

from loyalty import referrals
from loyalty.enum import ReferralRefusal, TransactionType
from loyalty.models import (
    PointsTransaction,
    Referral,
    ReferralCode,
    ReferralReward,
)
from loyalty.services import LoyaltyService
from loyalty.signals import handle_order_refunded_loyalty
from loyalty.tasks import process_order_points, reverse_order_points
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderItemFactory, PaymentTransactionFactory
from order.guest_claim import claim_guest_orders
from order.models.order import Order
from product.factories import ProductFactory
from shipping.enum.shipping_kind import ShippingKind
from tests.utils.concurrency import in_thread, race
from tests.utils.referrals import (
    FRIEND_POINTS,
    REFERRER_POINTS,
    invited,
    order_of,
    referrals_on,
    shopper,
)
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)
from user.factories.address import UserAddressFactory
from user.services.gdpr import anonymise_and_delete_user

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


@pytest.fixture
def referral(friend, referrer):
    return invited(friend, referrer)


def _ledger(user) -> list[tuple[str, int]]:
    return list(
        PointsTransaction.objects.filter(user=user)
        .order_by("pk")
        .values_list("transaction_type", "points")
    )


def _decision(referral: Referral) -> tuple[str, int, int]:
    reward = ReferralReward.objects.get(referral=referral)
    return reward.refusal, reward.referrer_points, reward.friend_points


def _refund_in_full(order: Order) -> None:
    Order.objects.filter(pk=order.pk).update(
        payment_status=PaymentStatus.REFUNDED
    )


PAID = ("", REFERRER_POINTS, FRIEND_POINTS)


class TestPaid:
    def test_both_are_paid_when_the_first_order_completes(
        self, referral, friend, referrer
    ):
        order = order_of(friend, number="12")

        process_order_points(order.id)

        assert _decision(referral) == PAID
        assert _ledger(friend) == [(TransactionType.BONUS, FRIEND_POINTS)]
        assert _ledger(referrer) == [(TransactionType.BONUS, REFERRER_POINTS)]
        assert ReferralReward.objects.get().order_id == order.pk

    def test_the_friends_points_name_no_order(self, referral, friend):
        """What names an order is reversed with it, and would be taken
        back twice."""
        process_order_points(order_of(friend, number="12").id)

        paid = PointsTransaction.objects.get(user=friend)
        assert paid.reference_order_id is None

    def test_the_referrers_points_name_neither_the_order_nor_the_friend(
        self, referral, friend, referrer
    ):
        process_order_points(order_of(friend, number="12").id)

        paid = PointsTransaction.objects.get(user=referrer)
        assert paid.reference_order_id is None
        assert paid.description == "Referral reward"

    def test_nothing_is_paid_at_signup(self, referral, friend, referrer):
        assert _ledger(friend) == []
        assert _ledger(referrer) == []
        assert not ReferralReward.objects.exists()

    def test_running_the_task_again_pays_nothing_more(
        self, referral, friend, referrer
    ):
        order = order_of(friend, number="12")
        process_order_points(order.id)
        process_order_points(order.id)
        process_order_points(order_of(friend, number="12").id)

        assert _ledger(friend) == [(TransactionType.BONUS, FRIEND_POINTS)]
        assert _ledger(referrer) == [(TransactionType.BONUS, REFERRER_POINTS)]

    def test_a_canceled_first_order_leaves_the_next_one_to_pay(
        self, referral, friend
    ):
        order_of(friend, number="12", status=OrderStatus.CANCELED)

        process_order_points(order_of(friend, number="12").id)

        assert _decision(referral) == PAID

    def test_a_store_may_pay_the_friend_alone(self, referral, friend, referrer):
        set_store_setting_int("LOYALTY_REFERRAL_REFERRER_POINTS", 0)

        process_order_points(order_of(friend, number="12").id)

        assert _decision(referral) == ("", 0, FRIEND_POINTS)
        assert _ledger(referrer) == []

    @pytest.mark.parametrize(
        "off", ["amounts", "programme", "nothing for the friend"]
    )
    def test_off_pays_nothing_and_decides_nothing(self, referral, friend, off):
        match off:
            case "programme":
                switch_store_settings(LOYALTY_ENABLED=False)
            case "amounts":
                referrals_on(referrer=0, friend=0)
            case _:
                referrals_on(friend=0)

        process_order_points(order_of(friend, number="12").id)

        assert not ReferralReward.objects.exists()
        assert _ledger(friend) == []

    def test_a_locker_both_use_is_not_a_shared_address(
        self, referral, friend, referrer
    ):
        locker = {"number": "", "shipping_kind": ShippingKind.PICKUP_POINT}
        order_of(referrer, **locker)

        process_order_points(order_of(friend, **locker).id)

        assert _decision(referral) == PAID

    @pytest.mark.parametrize("collects", ["friend", "referrer"])
    def test_a_locker_in_the_building_the_other_lives_in(
        self, referral, friend, referrer, collects
    ):
        """One of the two collects from the locker at Ermou 12 and the
        other has parcels brought to a flat there."""
        locker = {"shipping_kind": ShippingKind.PICKUP_POINT}
        order_of(
            referrer, number="12", **(locker if collects == "referrer" else {})
        )

        process_order_points(
            order_of(
                friend, number="12", **(locker if collects == "friend" else {})
            ).id
        )

        assert _decision(referral) == PAID


class TestRefused:
    def _refused(self, referral, order, reason):
        process_order_points(order.id)
        assert _decision(referral) == (reason, 0, 0)
        assert not PointsTransaction.objects.filter(
            transaction_type=TransactionType.BONUS
        ).exists()

    def test_a_guest_who_had_bought_before_is_no_new_friend(
        self, friend, referrer
    ):
        """The guest's orders join the account when it verifies the
        address, so the account itself has no order from before."""
        before = order_of(
            None,
            number="3",
            email="Friend@Example.com",
            created_at=timezone.now() - timedelta(days=90),
        )
        referral = invited(friend, referrer)
        claim_guest_orders(friend, "friend@example.com")
        assert Order.objects.get(pk=before.pk).user_id == friend.pk

        self._refused(
            referral,
            order_of(friend, number="12"),
            ReferralRefusal.EXISTING_CUSTOMER,
        )

    def test_an_unclaimed_order_of_the_address_counts_too(
        self, referral, friend
    ):
        order_of(
            None,
            number="3",
            email="friend@example.com",
            status=OrderStatus.DELIVERED,
            created_at=timezone.now() - timedelta(days=90),
        )

        self._refused(
            referral,
            order_of(friend, number="12"),
            ReferralRefusal.EXISTING_CUSTOMER,
        )

    def test_an_earlier_order_under_the_orders_own_email_counts(
        self, referral, friend
    ):
        order_of(
            shopper("other@example.com"),
            number="3",
            created_at=timezone.now() - timedelta(days=90),
        )

        self._refused(
            referral,
            order_of(friend, number="12", email="other@example.com"),
            ReferralRefusal.EXISTING_CUSTOMER,
        )

    def test_a_canceled_order_from_before_does_not_count(
        self, referral, friend
    ):
        order_of(
            None,
            number="3",
            email="friend@example.com",
            status=OrderStatus.CANCELED,
            created_at=timezone.now() - timedelta(days=90),
        )

        process_order_points(order_of(friend, number="12").id)

        assert _decision(referral) == PAID

    def test_a_first_order_made_as_a_guest_after_the_signup(
        self, referral, friend
    ):
        order_of(
            None,
            number="12",
            email="friend@example.com",
            created_at=timezone.now() - timedelta(minutes=5),
        )

        self._refused(
            referral,
            order_of(friend, number="12"),
            ReferralRefusal.EXISTING_CUSTOMER,
        )

    def test_the_order_is_under_an_address_of_the_referrer(
        self, referral, friend
    ):
        self._refused(
            referral,
            order_of(friend, number="12", email="REFERRER@example.com"),
            ReferralRefusal.SAME_EMAIL,
        )

    def test_the_friend_has_no_verified_address(self, referral, friend):
        EmailAddress.objects.filter(user=friend).update(verified=False)

        self._refused(
            referral,
            order_of(friend, number="12"),
            ReferralRefusal.UNVERIFIED_EMAIL,
        )

    @pytest.mark.parametrize(
        ("street", "number"),
        [("Ερμού", "12"), ("ΕΡΜΟΥ", " 12"), ("Ermou 12", ""), ("ermou", "12")],
    )
    def test_the_referrers_saved_address_in_any_spelling(
        self, referral, friend, referrer, street, number
    ):
        UserAddressFactory(
            user=referrer,
            street=street,
            street_number=number,
            zipcode="105 63",
        )

        self._refused(
            referral,
            order_of(friend, number="12"),
            ReferralRefusal.SAME_ADDRESS,
        )

    def test_an_address_the_referrer_ordered_to(
        self, referral, friend, referrer
    ):
        order_of(referrer, number="12", status=OrderStatus.PENDING)

        self._refused(
            referral,
            order_of(friend, number="12"),
            ReferralRefusal.SAME_ADDRESS,
        )

    def test_the_next_door_is_another_address(self, referral, friend, referrer):
        order_of(referrer, number="14", status=OrderStatus.PENDING)

        process_order_points(order_of(friend, number="12").id)

        assert _decision(referral) == PAID

    def test_a_wholesale_order(self, referral, friend):
        self._refused(
            referral,
            order_of(friend, number="12", metadata={"b2b_pricing": True}),
            ReferralRefusal.WHOLESALE_ORDER,
        )

    def test_a_referrer_who_deleted_their_account(
        self, referral, friend, referrer
    ):
        anonymise_and_delete_user(referrer)

        self._refused(
            referral,
            order_of(friend, number="12"),
            ReferralRefusal.REFERRER_GONE,
        )

    def test_a_refusal_is_final(self, referral, friend):
        refused = order_of(friend, number="12", metadata={"b2b_pricing": True})
        self._refused(referral, refused, ReferralRefusal.WHOLESALE_ORDER)

        self._refused(
            referral,
            order_of(friend, number="12"),
            ReferralRefusal.WHOLESALE_ORDER,
        )


class TestARefundedFirstOrder:
    """It pays nothing, and leaves the referral to the orders after it."""

    @pytest.fixture(
        params=[PaymentStatus.PARTIALLY_REFUNDED, PaymentStatus.REFUNDED]
    )
    def first(self, request, friend, referral):
        order = order_of(friend, number="12", payment_status=request.param)
        process_order_points(order.id)
        assert not ReferralReward.objects.exists()
        assert _ledger(friend) == []
        return order

    def test_the_next_one_pays(self, first, referral, friend, referrer):
        second = order_of(friend, number="12")

        process_order_points(second.id)

        assert _decision(referral) == PAID
        assert ReferralReward.objects.get().order_id == second.pk
        assert _ledger(referrer) == [(TransactionType.BONUS, REFERRER_POINTS)]

    def test_one_that_lost_a_dispute_too_refuses(self, first, referral, friend):
        TestChargedBack._lost_dispute(first)

        process_order_points(order_of(friend, number="40").id)

        assert _decision(referral) == (ReferralRefusal.ORDER_REFUNDED, 0, 0)
        assert ReferralReward.objects.get().order_id == first.pk

    def test_nor_does_one_refunded_in_steps_end_it(
        self, first, referral, friend
    ):
        _refund_in_full(first)
        reverse_order_points(first.id)
        assert not ReferralReward.objects.exists()

        process_order_points(order_of(friend, number="12").id)

        assert _decision(referral) == PAID

    def test_what_goes_back_after_the_reward_changes_nothing(
        self, referral, friend, referrer
    ):
        paying = order_of(friend, number="12")
        process_order_points(paying.id)
        Order.objects.filter(pk=paying.pk).update(
            payment_status=PaymentStatus.PARTIALLY_REFUNDED
        )

        process_order_points(order_of(friend, number="12").id)

        assert _decision(referral) == PAID
        assert ReferralReward.objects.get().order_id == paying.pk
        assert _ledger(referrer) == [(TransactionType.BONUS, REFERRER_POINTS)]

    @pytest.mark.parametrize(
        ("back", "kept"),
        [
            (PaymentStatus.PARTIALLY_REFUNDED, True),
            (PaymentStatus.REFUNDED, False),
        ],
    )
    def test_what_goes_back_while_it_is_decided(
        self, referral, friend, referrer, back, kept
    ):
        """As if it had come a moment later: all of it takes the reward back."""
        paying = order_of(friend, number="12")
        first_order = referrals._first_order

        def and_part_goes_back(*args):
            order = first_order(*args)
            Order.objects.filter(pk=paying.pk).update(payment_status=back)
            return order

        with patch.object(referrals, "_first_order", and_part_goes_back):
            process_order_points(paying.id)
        assert _decision(referral) == PAID

        if back == PaymentStatus.REFUNDED:
            reverse_order_points(paying.id)

        balance = PointsTransaction.objects.get_balance
        assert (balance(friend), balance(referrer)) == (
            (FRIEND_POINTS, REFERRER_POINTS) if kept else (0, 0)
        )


class TestChargedBack:
    """A lost card dispute moves neither status column, only the ledger."""

    @staticmethod
    def _lost_dispute(order: Order) -> None:
        charge = PaymentTransactionFactory(order=order)
        PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.CHARGEBACK,
            charge=charge,
            provider_reference="dp_lost",
        )

    def test_it_pays_no_referral_reward(self, referral, friend, referrer):
        order = order_of(friend, number="12")
        self._lost_dispute(order)

        process_order_points(order.id)

        assert _decision(referral) == (ReferralRefusal.ORDER_REFUNDED, 0, 0)
        assert _ledger(referrer) == []

    def test_nor_does_the_order_after_it(self, referral, friend):
        self._lost_dispute(order_of(friend, number="12"))

        process_order_points(order_of(friend, number="40").id)

        assert _decision(referral) == (ReferralRefusal.ORDER_REFUNDED, 0, 0)

    def test_the_order_earns_no_points_of_its_own(self, friend):
        order = order_of(friend, number="12")
        OrderItemFactory(order=order, product=ProductFactory(points=100))
        self._lost_dispute(order)

        assert LoyaltyService.get_order_points(order) == 0
        process_order_points(order.id)

        assert _ledger(friend) == []


class TestFriendsOfOneAddress:
    @pytest.fixture
    def second(self, referrer):
        second = shopper("me+2@example.com")
        invited(second, referrer)
        return second

    def test_a_second_friend_at_the_first_ones_address_pays_nobody(
        self, referral, friend, second, referrer
    ):
        process_order_points(order_of(friend, number="12").id)

        process_order_points(order_of(second, number="", street="ERMOU 12").id)

        assert _decision(second.referral) == (
            ReferralRefusal.FRIENDS_ADDRESS,
            0,
            0,
        )
        assert _ledger(second) == []
        assert _ledger(referrer) == [(TransactionType.BONUS, REFERRER_POINTS)]

    def test_a_reward_taken_back_keeps_its_address(
        self, referral, friend, second
    ):
        first = order_of(friend, number="12")
        process_order_points(first.id)
        _refund_in_full(first)
        reverse_order_points(first.id)

        process_order_points(order_of(second, number="12").id)

        assert _decision(second.referral)[0] == ReferralRefusal.FRIENDS_ADDRESS

    @pytest.mark.parametrize("number", ["-", "0", "", "χωρίς αριθμό"])
    @pytest.mark.parametrize("street", ["Χώρα", "Χώρα Νάξου", "28ης Οκτωβρίου"])
    def test_an_address_without_a_house_number_is_nobodys(
        self, referral, friend, second, referrer, street, number
    ):
        """A whole village writes it, so it neither makes two friends one
        household nor puts a friend at the referrer's."""
        village = {
            "street": street,
            "number": number,
            "zipcode": "84002",
            "city": "Νάξος",
        }
        order_of(referrer, status=OrderStatus.PENDING, **village)
        process_order_points(order_of(friend, **village).id)

        process_order_points(order_of(second, **village).id)

        assert _decision(referral) == PAID
        assert _decision(second.referral) == PAID

    def test_a_house_number_in_a_village_is_compared(
        self, referral, friend, second
    ):
        for account in (friend, second):
            process_order_points(
                order_of(
                    account, street="Χώρα", number="12", zipcode="84002"
                ).id
            )

        assert _decision(second.referral)[0] == ReferralRefusal.FRIENDS_ADDRESS

    def test_a_refused_friends_address_refuses_nobody(
        self, referral, friend, second
    ):
        process_order_points(
            order_of(
                friend, number="12", payment_status=PaymentStatus.REFUNDED
            ).id
        )

        process_order_points(order_of(second, number="12").id)

        assert _decision(second.referral) == PAID

    def test_friends_of_two_referrers_may_share_an_address(
        self, referral, friend
    ):
        other = shopper("other@example.com")
        invited(other, shopper("another.referrer@example.com"))
        process_order_points(order_of(friend, number="12").id)

        process_order_points(order_of(other, number="12").id)

        assert _decision(Referral.objects.get(friend=other)) == PAID

    @pytest.mark.parametrize("collects", ["first", "second", "both"])
    def test_a_pickup_point_is_not_compared(
        self, referral, friend, second, collects
    ):
        locker = {"shipping_kind": ShippingKind.PICKUP_POINT}
        for account, name in ((friend, "first"), (second, "second")):
            process_order_points(
                order_of(
                    account,
                    number="12",
                    **(locker if collects in {name, "both"} else {}),
                ).id
            )

        assert _decision(second.referral) == PAID


class TestLimit:
    @pytest.fixture(autouse=True)
    def _one_friend(self, _on):
        referrals_on(max_friends=1)

    def _second(self, referrer) -> tuple[Referral, Order]:
        second = shopper("second@example.com")
        return invited(second, referrer), order_of(second, number="40")

    def test_past_the_limit_only_the_friend_is_paid(
        self, referral, friend, referrer
    ):
        process_order_points(order_of(friend, number="12").id)
        later, order = self._second(referrer)

        process_order_points(order.id)

        assert _decision(later) == (
            ReferralRefusal.REFERRER_LIMIT,
            0,
            FRIEND_POINTS,
        )
        assert _ledger(referrer) == [(TransactionType.BONUS, REFERRER_POINTS)]

    def test_a_reward_taken_back_frees_its_place(
        self, referral, friend, referrer
    ):
        first = order_of(friend, number="12")
        process_order_points(first.id)
        _refund_in_full(first)
        reverse_order_points(first.id)
        later, order = self._second(referrer)

        process_order_points(order.id)

        assert _decision(later) == PAID

    @pytest.mark.parametrize("spender", ["referrer", "friend"])
    def test_points_that_did_not_come_back_keep_the_place(
        self, referral, friend, referrer, spender
    ):
        """The store keeps refunds from taking a balance below zero, so
        spent points are not taken back."""
        switch_store_settings(LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE=False)
        first = order_of(friend, number="12")
        process_order_points(first.id)
        PointsTransaction.objects.create(
            user=referrer if spender == "referrer" else friend,
            points=-1,
            transaction_type=TransactionType.REDEEM,
        )
        _refund_in_full(first)
        reverse_order_points(first.id)
        reward = ReferralReward.objects.get()
        assert (
            reward.referrer_points_taken_back,
            reward.friend_points_taken_back,
        ) == (
            (REFERRER_POINTS - 1, FRIEND_POINTS)
            if spender == "referrer"
            else (REFERRER_POINTS, FRIEND_POINTS - 1)
        )
        later, order = self._second(referrer)

        process_order_points(order.id)

        assert _decision(later)[0] == ReferralRefusal.REFERRER_LIMIT

    def test_a_friend_who_deletes_their_account_still_counts(
        self, referral, friend, referrer
    ):
        process_order_points(order_of(friend, number="12").id)
        anonymise_and_delete_user(friend)
        later, order = self._second(referrer)

        process_order_points(order.id)

        assert _decision(later)[0] == ReferralRefusal.REFERRER_LIMIT


class TestTakenBack:
    def test_a_full_refund_takes_both_rewards_back_once(
        self, referral, friend, referrer
    ):
        order = order_of(friend, number="12")
        process_order_points(order.id)
        _refund_in_full(order)

        reverse_order_points(order.id)
        reverse_order_points(order.id)

        assert _ledger(friend) == [
            (TransactionType.BONUS, FRIEND_POINTS),
            (TransactionType.ADJUST, -FRIEND_POINTS),
        ]
        assert _ledger(referrer) == [
            (TransactionType.BONUS, REFERRER_POINTS),
            (TransactionType.ADJUST, -REFERRER_POINTS),
        ]
        assert ReferralReward.objects.get().taken_back_at is not None

    def test_buying_again_pays_no_second_reward(
        self, referral, friend, referrer
    ):
        """Bought, returned and bought again: decided once, for good. To
        another address, as the first one's would refuse it anyway."""
        order = order_of(friend, number="12")
        process_order_points(order.id)
        _refund_in_full(order)
        reverse_order_points(order.id)
        taken_back = (_ledger(friend), _ledger(referrer))

        process_order_points(order_of(friend, number="40").id)

        assert (_ledger(friend), _ledger(referrer)) == taken_back
        balance = PointsTransaction.objects.get_balance
        assert (balance(friend), balance(referrer)) == (0, 0)
        assert ReferralReward.objects.get().order_id == order.pk

    @pytest.mark.parametrize(("negative", "left"), [(True, -40), (False, 0)])
    def test_points_already_spent_follow_the_stores_rule(
        self, referral, friend, referrer, negative, left
    ):
        switch_store_settings(LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE=negative)
        order = order_of(friend, number="12")
        process_order_points(order.id)
        PointsTransaction.objects.create(
            user=referrer, points=-40, transaction_type=TransactionType.REDEEM
        )
        _refund_in_full(order)

        reverse_order_points(order.id)

        assert PointsTransaction.objects.get_balance(referrer) == left

    def test_a_refund_after_the_friend_deleted_their_account(
        self,
        referral,
        friend,
        referrer,
        django_capture_on_commit_callbacks,
    ):
        order = order_of(friend, number="12")
        process_order_points(order.id)
        anonymise_and_delete_user(friend)
        _refund_in_full(order)
        order = Order.objects.get(pk=order.pk)
        assert order.user_id is None

        with django_capture_on_commit_callbacks(execute=True):
            handle_order_refunded_loyalty(sender=Order, order=order)

        assert PointsTransaction.objects.get_balance(referrer) == 0

    def test_a_guests_refund_queues_nothing(
        self, django_capture_on_commit_callbacks
    ):
        order = order_of(
            None, number="12", payment_status=PaymentStatus.REFUNDED
        )

        with (
            patch.object(reverse_order_points, "apply_async") as queued,
            django_capture_on_commit_callbacks(execute=True),
        ):
            handle_order_refunded_loyalty(sender=Order, order=order)

        queued.assert_not_called()


class TestTheCode:
    def test_an_account_keeps_the_code_it_first_got(self, referrer):
        first = referrals.code_for(referrer)

        assert referrals.code_for(referrer) == first
        assert len(first) == referrals.CODE_LENGTH
        assert ReferralCode.objects.filter(user=referrer).count() == 1

    def test_the_first_referral_stands(self, referral, friend):
        other = shopper("other@example.com")

        referrals.record_signup(friend, referrals.code_for(other))

        assert Referral.objects.get(friend=friend).referrer_id == (
            referral.referrer_id
        )

    def test_the_database_refuses_an_account_that_invites_itself(self, friend):
        with pytest.raises(IntegrityError), transaction.atomic():
            Referral.objects.create(friend=friend, referrer=friend)

    def test_the_database_refuses_a_second_reward(self, referral):
        ReferralReward.objects.create(referral=referral)

        with pytest.raises(IntegrityError), transaction.atomic():
            ReferralReward.objects.create(referral=referral)


@pytest.mark.django_db(transaction=True)
class TestAtTheSameMoment:
    def test_two_first_orders_completing_together_pay_once(
        self, referral, friend, referrer
    ):
        orders = [order_of(friend, number="12").id for _ in range(2)]
        waiting = iter(orders)
        pick = threading.Lock()

        def complete():
            with pick:
                order_id = next(waiting)
            return process_order_points(order_id)

        _results, failures = race(complete)

        assert not failures
        assert _decision(referral) == PAID
        assert ReferralReward.objects.get().order_id == orders[0]
        assert _ledger(friend) == [(TransactionType.BONUS, FRIEND_POINTS)]
        assert _ledger(referrer) == [(TransactionType.BONUS, REFERRER_POINTS)]

    def test_two_friends_of_one_address_completing_together_pay_once(
        self, referral, friend, referrer
    ):
        second = shopper("second@example.com")
        invited(second, referrer)
        waiting = iter(
            [order_of(who, number="12").id for who in (friend, second)]
        )
        pick = threading.Lock()

        def complete():
            with pick:
                order_id = next(waiting)
            return process_order_points(order_id)

        _results, failures = race(complete)

        assert not failures
        assert _ledger(referrer) == [(TransactionType.BONUS, REFERRER_POINTS)]

    def test_two_friends_completing_together_pass_the_limit_once(
        self, referral, friend, referrer
    ):
        referrals_on(max_friends=1)
        second = shopper("second@example.com")
        invited(second, referrer)
        waiting = iter(
            [
                order_of(friend, number="12").id,
                order_of(second, number="40").id,
            ]
        )
        pick = threading.Lock()

        def complete():
            with pick:
                order_id = next(waiting)
            return process_order_points(order_id)

        _results, failures = race(complete)

        assert not failures
        assert _ledger(referrer) == [(TransactionType.BONUS, REFERRER_POINTS)]

    def test_a_refund_waits_for_the_reward_being_paid(
        self, referral, friend, referrer
    ):
        """The refund commits after the reward was judged and before it
        is written: the reversal waits for it, then takes it back."""
        order = order_of(friend, number="12")
        failures: list[BaseException] = []

        with transaction.atomic():
            referrals.settle(friend.pk)

            def refund():
                _refund_in_full(order)
                reverse_order_points(order.id)

            worker = in_thread(refund, failures)
            assert worker.blocked_within(30)
        worker.finish(60)

        assert not failures
        assert PointsTransaction.objects.get_balance(friend) == 0
        assert PointsTransaction.objects.get_balance(referrer) == 0
