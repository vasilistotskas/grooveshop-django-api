"""A guest's orders join the account that proves it owns the same address.

The claim runs on the two events that prove an address (allauth's
``email_confirmed``, and a social signup's ``user_signed_up``, whose
address arrives verified) and never on an unverified one. It is a link and
nothing else: no email, no notification, no loyalty points.
"""

from __future__ import annotations

import logging

import pytest
from allauth.account.models import EmailAddress
from allauth.account.signals import email_confirmed, user_signed_up
from django.contrib import admin as django_admin
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.db.models.signals import post_save
from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from emails.models import EmailLog
from loyalty.models import PointsTransaction
from notification.models.user import NotificationUser
from order.enum.status import OrderStatus
from order.factories.order import OrderFactory
from order.guest_claim import claim_guest_orders
from order.models.history import OrderHistory
from order.models.order import Order
from user.factories.account import UserAccountFactory
from user.tasks import claim_signup_guest_data

pytestmark = pytest.mark.django_db

ADDRESS = "buyer@example.com"


def _guest_order(
    email: str = ADDRESS, *, status: OrderStatus = OrderStatus.COMPLETED
) -> Order:
    created = OrderFactory(
        user=None, email=email, status=status, num_order_items=0
    )
    return Order.objects.get(pk=created.pk)


def _account(address: str = ADDRESS, *, verified: bool):
    user = UserAccountFactory(email=address)
    EmailAddress.objects.filter(user=user).delete()
    EmailAddress.objects.create(
        user=user, email=address, verified=verified, primary=True
    )
    return user


def _confirm(user) -> None:
    """Prove the account's address in a signed-out request, as a code or
    a link from the mailbox does."""
    address = EmailAddress.objects.get(user=user)
    request = RequestFactory().post("/")
    request.user = AnonymousUser()
    SessionMiddleware(lambda _: HttpResponse()).process_request(request)
    email_confirmed.send(
        sender=EmailAddress, request=request, email_address=address
    )


def _owners(*orders: Order) -> list[int | None]:
    return [Order.objects.get(pk=order.pk).user_id for order in orders]


class TestVerifiedAddress:
    def test_confirming_the_address_attaches_exactly_the_matching_orders(
        self,
    ):
        # The stored email differs in case from the verified address.
        matching = [_guest_order("Buyer@Example.COM"), _guest_order(ADDRESS)]
        other_address = _guest_order("someone.else@example.com")
        owned = OrderFactory(
            user=UserAccountFactory(), email=ADDRESS, num_order_items=0
        )
        owner_before = owned.user_id
        user = _account(verified=True)

        _confirm(user)

        assert _owners(*matching) == [user.pk, user.pk]
        assert _owners(other_address) == [None]
        assert _owners(owned) == [owner_before]

    def test_the_address_is_compared_whole_not_as_a_part(self):
        near = [
            _guest_order("xbuyer@example.com"),
            _guest_order("buyer@example.com.au"),
        ]
        user = _account(verified=True)

        _confirm(user)

        assert _owners(*near) == [None, None]

    def test_a_non_ascii_letter_in_another_case_is_another_mailbox(self):
        other = _guest_order("ΜΑΡΙΑ@example.com")
        same = _guest_order("μαρια@EXAMPLE.com")
        user = _account("μαρια@example.com", verified=True)

        _confirm(user)

        assert _owners(other, same) == [None, user.pk]

    def test_a_social_signup_with_a_verified_address_attaches(self):
        order = _guest_order()
        user = _account(verified=True)

        user_signed_up.send(sender=type(user), request=None, user=user)

        assert _owners(order) == [user.pk]

    def test_a_signup_claims_only_the_addresses_it_verified(self):
        at_signup = _guest_order()
        later = _guest_order("later@example.com")
        user = _account(verified=True)
        signed_up_with = EmailAddress.objects.get(user=user)
        EmailAddress.objects.create(
            user=user, email="later@example.com", verified=True
        )

        claim_signup_guest_data(user.pk, [signed_up_with.pk])

        assert _owners(at_signup, later) == [user.pk, None]

    def test_a_signup_address_unverified_since_attaches_nothing(self):
        order = _guest_order()
        user = _account(verified=True)
        address = EmailAddress.objects.get(user=user)
        address.verified = False
        address.save(update_fields=["verified"])

        claim_signup_guest_data(user.pk, [address.pk])

        assert _owners(order) == [None]

    def test_a_soft_deleted_order_is_attached_too(self):
        """Ownership follows the address: the export and the erasure read a
        hidden order as the subject's (``_subject_orders``)."""
        order = _guest_order()
        order.delete()
        assert Order.objects.filter(pk=order.pk).count() == 0
        user = _account(verified=True)

        _confirm(user)

        assert Order.objects.all_with_deleted().get(pk=order.pk).user_id == (
            user.pk
        )


class TestUnverifiedAddress:
    def test_confirming_an_unverified_row_attaches_nothing(self):
        order = _guest_order()
        user = _account(verified=False)

        _confirm(user)

        assert _owners(order) == [None]

    def test_a_signup_with_an_unverified_address_attaches_nothing(self):
        order = _guest_order()
        user = _account(verified=False)

        user_signed_up.send(sender=type(user), request=None, user=user)

        assert _owners(order) == [None]

    def test_an_order_another_account_owns_never_moves(self):
        owner = UserAccountFactory(email="owner@example.com")
        owned = OrderFactory(user=owner, email=ADDRESS, num_order_items=0)
        guest = _guest_order()
        user = _account(verified=True)

        _confirm(user)

        assert _owners(owned, guest) == [owner.pk, user.pk]


class TestALink:
    def test_the_claim_saves_no_order(self, monkeypatch):
        """One ``UPDATE``: no ``Order.save()`` runs and no ``post_save``
        is sent, so no receiver of a saved order fires again."""
        order = _guest_order()
        user = _account(verified=True)
        saved = []

        def refuse_save(*args, **kwargs):
            raise AssertionError("Order.save() ran")

        def record(sender, instance, **kwargs):
            saved.append(instance.pk)

        monkeypatch.setattr(Order, "save", refuse_save)
        post_save.connect(record, sender=Order, weak=False)
        try:
            _confirm(user)
        finally:
            post_save.disconnect(record, sender=Order)

        assert _owners(order) == [user.pk]
        assert saved == []

    def test_the_claim_sends_nothing_and_awards_nothing(self):
        """An order created guest, completed and placed already ran every
        receiver it will. Attaching it sends no email, writes no
        notification and earns no loyalty points."""
        orders = [
            _guest_order(status=OrderStatus.COMPLETED),
            _guest_order(status=OrderStatus.DELIVERED),
            _guest_order(status=OrderStatus.PENDING),
        ]
        user = _account(verified=True)
        mail.outbox.clear()
        EmailLog.objects.all().delete()
        NotificationUser.objects.all().delete()
        PointsTransaction.objects.all().delete()
        history_before = OrderHistory.objects.count()

        _confirm(user)

        assert _owners(*orders) == [user.pk] * 3
        assert mail.outbox == []
        assert EmailLog.objects.count() == 0
        assert NotificationUser.objects.count() == 0
        assert PointsTransaction.objects.count() == 0
        assert OrderHistory.objects.count() == history_before

    def test_the_order_keeps_its_uuid_and_its_data(self):
        order = _guest_order()
        before = (order.uuid, order.email, order.status, order.first_name)
        user = _account(verified=True)

        _confirm(user)

        order.refresh_from_db()
        assert (
            order.uuid,
            order.email,
            order.status,
            order.first_name,
        ) == before

    def test_updated_at_moves_because_the_order_changed(self):
        order = _guest_order()
        stamp = order.updated_at
        user = _account(verified=True)

        _confirm(user)

        order.refresh_from_db()
        assert order.updated_at > stamp

    def test_one_info_line_names_the_user_and_the_count_never_the_email(
        self, caplog
    ):
        for _ in range(2):
            _guest_order()
        user = _account(verified=True)

        with caplog.at_level(logging.INFO, logger="order.guest_claim"):
            _confirm(user)

        records = [r for r in caplog.records if r.name == "order.guest_claim"]
        assert [r.levelno for r in records] == [logging.INFO]
        assert records[0].getMessage() == (
            f"Claimed 2 guest order(s) for user {user.pk}"
        )
        assert ADDRESS not in caplog.text

    def test_nothing_to_attach_logs_nothing(self, caplog):
        user = _account(verified=True)

        with caplog.at_level(logging.INFO, logger="order.guest_claim"):
            assert claim_guest_orders(user, ADDRESS) == 0

        assert [
            r for r in caplog.records if r.name == "order.guest_claim"
        ] == []

    def test_a_second_claim_attaches_nothing_more(self):
        _guest_order()
        user = _account(verified=True)

        assert claim_guest_orders(user, ADDRESS) == 1
        assert claim_guest_orders(user, ADDRESS) == 0


class TestWhatTheShopperSees:
    def test_the_account_lists_the_order_and_the_uuid_link_follows_the_account_rule(
        self,
    ):
        """After the claim the order is an account holder's
        (``Order.served_as_guest`` is False on a store with customer
        accounts): its owner reads it signed in, and its uuid no longer
        opens it without a sign-in, as for every order of an account."""
        order = _guest_order()
        user = _account(verified=True)

        _confirm(user)

        signed_in = APIClient()
        signed_in.force_authenticate(user=user)
        listed = signed_in.get(reverse("order-my-orders")).json()
        assert [row["id"] for row in listed["results"]] == [order.pk]
        assert (
            signed_in.get(
                reverse("order-detail", kwargs={"pk": order.pk})
            ).status_code
            == status.HTTP_200_OK
        )
        anonymous = APIClient().get(
            reverse("order-retrieve-by-uuid", kwargs={"uuid": str(order.uuid)})
        )
        assert anonymous.status_code == status.HTTP_403_FORBIDDEN


class TestTheAdminForm:
    def test_the_change_form_cannot_write_the_owner_back(self, rf, admin_user):
        """A change form opened before a claim and saved after it would
        write the empty owner back: the owner is not on the form."""
        order = _guest_order()
        request = rf.get("/")
        request.user = admin_user

        form = django_admin.site._registry[Order].get_form(request, order)

        assert "user" not in form.base_fields
