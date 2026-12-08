"""A guest order's uuid is a key, and it works for a limited time.

It reads the customer's name, email, phone and address without a login, so a
key that lasts for ever outlives every place it has been seen.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIRequestFactory

from core.api.permissions import IsOwnerOrAdminOrGuest
from order.models.order import Order
from order.views.order.viewset import OrderViewSet
from tests.utils.store_settings import switch_store_settings


@pytest.fixture(autouse=True)
def _window(settings):
    settings.GUEST_ORDER_ACCESS_DAYS = 14


def _order(age_days: float = 0) -> Order:
    return Order(
        uuid=uuid4(),
        user=None,
        created_at=timezone.now() - timedelta(days=age_days),
    )


class TestOpensForGuest:
    def test_a_recent_order_opens_with_its_uuid(self):
        order = _order(age_days=13)
        assert order.opens_for_guest(str(order.uuid)) is True

    def test_an_older_order_does_not(self):
        order = _order(age_days=15)
        assert order.opens_for_guest(str(order.uuid)) is False

    def test_only_the_canonical_spelling_opens(self):
        """One rule with the payment throttle (``core.canonical_uuid``):
        the same uuid in upper case, without hyphens or in braces opens
        nothing."""
        order = _order()
        for spelling in (
            str(order.uuid).upper(),
            order.uuid.hex,
            "{" + str(order.uuid) + "}",
        ):
            assert order.opens_for_guest(spelling) is False

    @pytest.mark.parametrize("wrong", [None, "", "not-the-uuid"])
    def test_a_wrong_uuid_does_not(self, wrong):
        assert _order().opens_for_guest(wrong) is False

    def test_it_accepts_the_uuid_object_a_url_converter_gives(self):
        order = _order()
        assert order.opens_for_guest(order.uuid) is True


class TestOpensByEmail:
    """A number is no secret, so the email the order was placed with is
    the key (``POST /order/lookup``), in the window its uuid has."""

    def _order(self, age_days: float = 0, **fields) -> Order:
        order = _order(age_days)
        order.email = "guest@example.com"
        for name, value in fields.items():
            setattr(order, name, value)
        return order

    def test_the_email_opens_a_recent_guest_order(self):
        assert self._order(13).opens_by_email("guest@example.com") is True

    def test_it_is_compared_as_a_mailbox_is(self):
        order = self._order()
        assert order.opens_by_email(" Guest@Example.COM ") is True

    def test_an_older_order_does_not_open(self):
        assert self._order(15).opens_by_email("guest@example.com") is False

    @pytest.mark.parametrize("wrong", [None, "", "  ", "x@example.com", 5])
    def test_another_email_does_not(self, wrong):
        assert self._order().opens_by_email(wrong) is False

    def test_an_account_holders_order_does_not(self):
        order = self._order(user_id=1)
        assert order.opens_by_email("guest@example.com") is False

    @pytest.mark.django_db
    def test_without_accounts_an_account_holders_order_does(
        self, bind_tenant_and_schema
    ):
        """Every order of a store that signs no shopper in is served as a
        guest's (``Order.served_as_guest``)."""
        switch_store_settings(CUSTOMER_ACCOUNTS_ENABLED=False)
        bind_tenant_and_schema(SimpleNamespace(schema_name="a_store"))
        order = self._order(user_id=1)
        assert order.opens_by_email("guest@example.com") is True


class TestTheTwoPlacesThatCheckIt:
    def _permission(self, order: Order, uuid: object) -> bool:
        request = APIRequestFactory().get("/", {"uuid": str(uuid)})
        request.query_params = request.GET
        request.user = None
        request.parser_context = {"kwargs": {}}
        return IsOwnerOrAdminOrGuest().has_object_permission(
            request, None, order
        )

    def test_the_shared_permission_refuses_an_old_order(self):
        old = _order(age_days=15)
        assert self._permission(old, old.uuid) is False

    def test_the_shared_permission_opens_a_recent_order(self):
        recent = _order(age_days=1)
        assert self._permission(recent, recent.uuid) is True

    def _view_check(self, order: Order) -> None:
        view = OrderViewSet()
        view.action = "retrieve_by_uuid"
        view.kwargs = {"uuid": str(order.uuid)}
        request = APIRequestFactory().get("/")
        request.query_params = request.GET
        request.user = None
        view.check_object_permissions(request, order)

    def test_the_order_views_refuse_an_old_order(self):
        with pytest.raises(PermissionDenied):
            self._view_check(_order(age_days=15))

    def test_the_order_views_open_a_recent_order(self):
        self._view_check(_order(age_days=1))
