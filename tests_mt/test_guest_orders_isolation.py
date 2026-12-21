"""A guest's orders join the account in the store that verified the address.

``Order`` and ``UserAccount`` exist in every store's schema, so the same
address can hold a guest order in two stores. The main suite strips
multi-tenancy; this lane runs the real router and shows the claim, run for
an address verified in one store, reads and writes that store's table only.
"""

from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress
from allauth.account.signals import email_confirmed
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory
from django_tenants.utils import schema_context

from order.factories.order import OrderFactory
from order.models.order import Order
from user.factories.account import UserAccountFactory

ADDRESS = "shared.buyer@example.com"


@pytest.fixture(autouse=True)
def _cleanup(mt_tenant, mt_tenant_b):
    yield
    for schema in (mt_tenant.schema_name, mt_tenant_b.schema_name):
        with schema_context(schema):
            Order.objects.all_with_deleted().delete()
            EmailAddress.objects.all().delete()


def _guest_order() -> int:
    created = OrderFactory(user=None, email=ADDRESS, num_order_items=0)
    return created.pk


@pytest.mark.django_db
def test_an_address_verified_in_one_store_attaches_that_stores_orders_only(
    mt_tenant, mt_tenant_b
):
    with schema_context(mt_tenant.schema_name):
        in_a = _guest_order()
    with schema_context(mt_tenant_b.schema_name):
        in_b = _guest_order()

    with schema_context(mt_tenant.schema_name):
        user = UserAccountFactory(email=ADDRESS)
        EmailAddress.objects.filter(user=user).delete()
        address = EmailAddress.objects.create(
            user=user, email=ADDRESS, verified=True, primary=True
        )
        request = RequestFactory().post("/")
        request.user = AnonymousUser()
        SessionMiddleware(lambda _: HttpResponse()).process_request(request)
        email_confirmed.send(
            sender=EmailAddress, request=request, email_address=address
        )
        assert Order.objects.get(pk=in_a).user_id == user.pk

    with schema_context(mt_tenant_b.schema_name):
        assert Order.objects.get(pk=in_b).user_id is None
