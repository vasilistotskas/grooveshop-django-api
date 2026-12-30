"""The withdrawal function's API (``order.views.withdrawal``).

The public pair opens a guest order by its number and the email it was
placed with, for as long as the withdrawal period runs; an account's order
opens only to its signed-in owner. Everything that opens nothing is the
same 404.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.conf import settings
from django.core.cache.backends.locmem import LocMemCache
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import (
    APIClient,
    APIRequestFactory,
    force_authenticate,
)

from order.enum.status import OrderStatus
from order.models import Order, OrderHistory, OrderWithdrawal
from order.throttles import OrderLookupThrottle
from order.views.withdrawal import OrderWithdrawalViewSet
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.withdrawals import delivered, withdrawal_order
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

LOOKUP_URL = reverse("order-withdrawal-lookup")
CREATE_URL = reverse("order-withdrawal-create")


@pytest.fixture(autouse=True)
def _guest_window(settings):
    settings.GUEST_ORDER_ACCESS_DAYS = 14


def _client(user=None) -> APIClient:
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client


def _lookup(order_id: int, email: str):
    return _client().post(
        LOOKUP_URL, {"orderId": order_id, "email": email}, format="json"
    )


def _statement(order: Order, *, user=None, **body):
    """``POST /order/withdrawal`` for one unit of the order's first line."""
    item = order.items.order_by("pk").first()
    assert item is not None
    body = {
        "orderId": order.pk,
        "key": str(uuid4()),
        "fullName": "Maria Papadopoulou",
        "lines": [{"item": item.pk, "quantity": 1}],
        **body,
    }
    return _client(user).post(CREATE_URL, body, format="json")


def _list(order: Order, user=None):
    url = reverse("order-withdrawals", kwargs={"pk": order.pk})
    return _client(user).get(url)


def _eligibility(order: Order, user=None):
    url = reverse("order-withdrawal-eligibility", kwargs={"pk": order.pk})
    return _client(user).get(url)


def _guest_order(**fields) -> Order:
    return withdrawal_order(2, user=None, email="guest@example.com", **fields)


def _account_order(**fields) -> Order:
    user = UserAccountFactory()
    return withdrawal_order(2, user=user, email=user.email, **fields)


class TestLookup:
    def test_a_guest_order_opens_by_email_past_the_guest_window(
        self, a_plain_wednesday
    ):
        order = _guest_order(status=OrderStatus.DELIVERED)
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=60)
        )
        delivered(order, days_ago=3)
        item = order.items.get()

        response = _lookup(order.pk, "GUEST@example.com")

        assert response.status_code == status.HTTP_200_OK, response.content
        # Delivered Sunday 15 Nov: the 14th day is Sunday 29 Nov, so the
        # period ends with Monday 30 Nov (Regulation 1182/71 art. 3(4)).
        assert response.json() == {
            "deadline": "2026-11-30",
            "lines": [
                {"item": item.pk, "name": item.product_name, "quantity": 2}
            ],
        }

    def test_an_account_order_never_opens_by_email(self):
        """An account holder withdraws signed in: knowing their email opens
        nothing (owner, 2026-12-14)."""
        order = _account_order(status=OrderStatus.DELIVERED)
        delivered(order, days_ago=3)

        response = _lookup(order.pk, order.email)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["code"] == "withdrawal_not_available"

    def test_a_guest_order_not_delivered_yet_has_no_deadline(self):
        order = _guest_order()

        response = _lookup(order.pk, "guest@example.com")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["deadline"] is None


class TestOneAnswerForNothing:
    def test_wrong_email_unknown_number_and_a_closed_order(self):
        order = _guest_order()
        closed = _guest_order(status=OrderStatus.CANCELED)
        attempts = [
            (order.pk, "someone@example.com"),
            (order.pk + 1_000_000, "guest@example.com"),
            (closed.pk, "guest@example.com"),
        ]

        looked_up = [_lookup(*attempt) for attempt in attempts]
        item = order.items.get()
        stated = [
            _statement(
                order,
                orderId=order_id,
                email=email,
                lines=[{"item": item.pk, "quantity": 1}],
            )
            for order_id, email in attempts
        ]

        responses = looked_up + stated
        assert [r.status_code for r in responses] == [404] * 6
        assert all(r.json() == responses[0].json() for r in responses)
        assert responses[0].json()["code"] == "withdrawal_not_available"
        assert not OrderWithdrawal.objects.exists()


class TestStatement:
    def test_a_guest_states_with_number_and_email(self):
        order = _guest_order()
        item = order.items.get()

        response = _statement(order, email="Guest@Example.com")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        withdrawal = OrderWithdrawal.objects.get()
        body = response.json()
        submitted_at = body.pop("submittedAt")
        assert submitted_at is not None
        assert body == {
            "id": withdrawal.pk,
            "orderId": order.pk,
            "fullName": "Maria Papadopoulou",
            "email": "guest@example.com",
            "reason": "",
            "status": "submitted",
            "statusDisplay": withdrawal.get_status_display(),
            "lines": [
                {"item": item.pk, "name": item.product_name, "quantity": 1}
            ],
        }
        note = OrderHistory.objects.get(
            order=order, new_value__withdrawal_id=withdrawal.pk
        )
        assert note.user is None

    def test_the_same_key_sent_twice_records_one_statement(self, monkeypatch):
        order = _guest_order()
        key = str(uuid4())
        queued = []
        # The suite runs on_commit callbacks at once; count them instead.
        monkeypatch.setattr(
            transaction,
            "on_commit",
            lambda func, using=None, robust=False: queued.append(func),
        )

        first = _statement(order, email="guest@example.com", key=key)
        again = _statement(order, email="guest@example.com", key=key)

        assert first.status_code == again.status_code == status.HTTP_201_CREATED
        assert first.json() == again.json()
        assert OrderWithdrawal.objects.filter(order=order).count() == 1
        # The acknowledgement and the store alert, queued once.
        assert len(queued) == 2

    def test_a_key_used_for_another_order_is_refused(self):
        order, other = _guest_order(), _guest_order()
        key = str(uuid4())
        _statement(order, email="guest@example.com", key=key)

        response = _statement(other, email="guest@example.com", key=key)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not OrderWithdrawal.objects.filter(order=other).exists()

    def test_a_reason_is_kept_but_bounded(self):
        order = _guest_order()

        too_long = _statement(
            order, email="guest@example.com", reason="x" * 1001
        )
        stated = _statement(
            order, email="guest@example.com", reason="  Too small  "
        )

        assert too_long.status_code == status.HTTP_400_BAD_REQUEST
        assert stated.status_code == status.HTTP_201_CREATED
        assert OrderWithdrawal.objects.get().reason == "Too small"

    def test_an_anonymous_statement_needs_the_email(self):
        order = _guest_order()

        response = _statement(order)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "email" in response.json()["fields"]
        assert not OrderWithdrawal.objects.exists()

    def test_more_units_than_are_left_write_nothing(self):
        order = _guest_order()
        item = order.items.get()

        response = _statement(
            order,
            email="guest@example.com",
            lines=[{"item": item.pk, "quantity": 3}],
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "withdrawal_quantity_exceeded"
        assert not OrderWithdrawal.objects.exists()


class TestOwner:
    def test_the_owner_states_by_order_id_alone(self):
        order = _account_order()

        response = _statement(order, user=order.user)

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["email"] == order.email
        note = OrderHistory.objects.get(
            order=order, new_value__withdrawal_id=response.json()["id"]
        )
        assert note.user == order.user

    def test_another_shopper_cannot(self):
        order = _account_order()

        response = _statement(order, user=UserAccountFactory())

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not OrderWithdrawal.objects.exists()

    def test_the_owner_lists_their_statements(self):
        order = _account_order()
        _statement(order, user=order.user)
        OrderWithdrawal.objects.update(staff_note="Call them back")

        response = _list(order, order.user)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [row["orderId"] for row in response.json()] == [order.pk]
        assert "staffNote" not in response.json()[0]

    def test_the_owner_reads_what_is_left(self, a_plain_wednesday):
        order = _account_order(status=OrderStatus.DELIVERED)
        delivered(order, days_ago=3)
        item = order.items.get()
        _statement(order, user=order.user)

        response = _eligibility(order, order.user)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "deadline": "2026-11-30",
            "lines": [
                {"item": item.pk, "name": item.product_name, "quantity": 1}
            ],
        }

    def test_nobody_else_reads_it(self):
        order = _account_order()
        guest = _guest_order()

        assert _eligibility(order).status_code == status.HTTP_401_UNAUTHORIZED
        for response in (
            _eligibility(order, UserAccountFactory()),
            _eligibility(guest, UserAccountFactory()),
        ):
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["code"] == "withdrawal_not_available"

    def test_an_order_past_its_period_reads_as_nothing_open(self):
        order = _account_order(status=OrderStatus.DELIVERED)
        delivered(order, days_ago=60)

        response = _eligibility(order, order.user)

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_the_owner_read_is_outside_the_public_budget(self):
        view = OrderWithdrawalViewSet()
        view.action = "eligibility_for_order"

        assert not any(
            isinstance(throttle, OrderLookupThrottle)
            for throttle in view.get_throttles()
        )

    def test_nobody_else_lists_them(self):
        order = _account_order()

        assert _list(order).status_code == status.HTTP_401_UNAUTHORIZED
        assert (
            _list(order, UserAccountFactory()).status_code
            == status.HTTP_404_NOT_FOUND
        )


class TestEmails:
    @pytest.fixture
    def store(self):
        previous = bind_store_tenant(
            store_tenant("acme", contact_email="shop@acme.test", owner_email="")
        )
        yield
        unbind_store_tenant(previous)

    def test_a_statement_mails_the_shopper_and_the_store_on_commit(
        self, store, mailoutbox, monkeypatch
    ):
        order = _guest_order()
        mailoutbox.clear()
        deferred = []
        # The suite runs on_commit callbacks at once; hold them back.
        monkeypatch.setattr(
            transaction,
            "on_commit",
            lambda func, using=None, robust=False: deferred.append(func),
        )

        response = _statement(order, email="guest@example.com")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert mailoutbox == []
        for callback in deferred:
            callback()
        assert sorted(message.to for message in mailoutbox) == [
            ["guest@example.com"],
            ["shop@acme.test"],
        ]


class TestBudget:
    @pytest.fixture
    def two_a_minute(self, monkeypatch):
        """The suite runs with every rate off, and its Redis is shared by
        all workers: the budget counts in a cache of this test's own."""
        monkeypatch.setattr(
            OrderLookupThrottle, "rate", "2/minute", raising=False
        )
        monkeypatch.setattr(
            OrderLookupThrottle,
            "cache",
            LocMemCache(f"withdrawal-{uuid4()}", {}),
            raising=False,
        )

    def test_the_lookup_and_the_statement_share_one_budget(self, two_a_minute):
        order = _guest_order()

        codes = [
            _lookup(order.pk, "guest@example.com").status_code,
            _statement(order, email="guest@example.com").status_code,
            _lookup(order.pk, "guest@example.com").status_code,
        ]

        assert codes == [
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
            status.HTTP_429_TOO_MANY_REQUESTS,
        ]

    def test_signing_in_opens_no_budget_of_its_own(self, two_a_minute):
        guest_order = _guest_order()
        first, second = _account_order(), _account_order()

        codes = [
            _lookup(guest_order.pk, "guest@example.com").status_code,
            _statement(first, user=first.user).status_code,
            _statement(second, user=second.user).status_code,
        ]

        assert codes == [
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
            status.HTTP_429_TOO_MANY_REQUESTS,
        ]

    def test_it_is_the_order_lookups_budget(self):
        for action in ("lookup", "create"):
            view = OrderWithdrawalViewSet()
            view.action = action

            assert any(
                isinstance(throttle, OrderLookupThrottle)
                for throttle in view.get_throttles()
            )

    def test_signed_in_or_not_one_bucket(self):
        signed_in = APIRequestFactory().post(LOOKUP_URL)
        force_authenticate(signed_in, user=UserAccountFactory())
        anonymous = APIRequestFactory().post(LOOKUP_URL)

        def key(request):
            return OrderLookupThrottle().get_cache_key(
                Request(request), view=None
            )

        assert key(signed_in) == key(anonymous)

    def test_the_budget_fails_closed_and_has_a_rate(self):
        assert OrderLookupThrottle.fail_closed is True
        assert (
            OrderLookupThrottle.scope
            in settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        )
