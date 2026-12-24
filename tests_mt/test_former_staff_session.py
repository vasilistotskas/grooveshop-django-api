"""A platform identity with no staff role in a store is no sign-in there.

Its id comes from the public schema, so it can equal a customer's, and every
ownership check compares ids. A removed team member keeps their session (and
``is_staff``, for any other store), so the store must not read it as that
customer. The main suite has one user table and cannot hold both rows.
"""

from __future__ import annotations

import secrets

import pytest
from django.urls import reverse
from django_tenants.test.client import TenantClient
from django_tenants.utils import get_public_schema_name, schema_context

from blog.factories.post import BlogPostFactory
from blog.models.comment import BlogComment
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from user.factories.address import UserAddressFactory
from user.models import UserAccount

pytestmark = pytest.mark.django_db

SHARED_ID = 900_800
PASSWORD = secrets.token_urlsafe(16)


@pytest.fixture
def team_member(mt_tenant):
    with schema_context(get_public_schema_name()):
        staff = UserAccount.objects.create_user(
            id=SHARED_ID,
            email="mt-former-staff@example.com",
            password=PASSWORD,
            is_staff=True,
        )
        membership = UserTenantMembership.objects.create(
            user=staff,
            tenant=mt_tenant,
            role=TenantMembershipRole.STAFF,
            is_active=True,
        )
    return staff, membership


@pytest.fixture
def customer_rows(mt_tenant):
    with schema_context(mt_tenant.schema_name):
        shopper = UserAccount.objects.create_user(
            id=SHARED_ID,
            email="mt-former-shopper@example.com",
            password=PASSWORD,
        )
        post = BlogPostFactory(num_tags=0, num_comments=0, is_published=True)
        comment = BlogComment(user=shopper, post=post, approved=False)
        comment.set_current_language("el")
        comment.content = "Περιμένει"
        comment.save()
        UserAddressFactory(user=shopper)
    return comment


def test_a_removed_team_member_is_not_the_customer_with_the_same_id(
    mt_tenant, team_member, customer_rows
):
    staff, membership = team_member
    client = TenantClient(mt_tenant)
    # The store's sessions live in its schema.
    with schema_context(mt_tenant.schema_name):
        client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)
    comment_url = reverse("blog-comment-detail", args=[customer_rows.pk])
    addresses_url = reverse("user-address-list")
    # While on the team, the session is staff's: it sees the waiting comment.
    assert client.get(comment_url).status_code == 200

    with schema_context(get_public_schema_name()):
        membership.is_active = False
        membership.save()

    assert client.get(comment_url).status_code == 404
    assert client.get(addresses_url).status_code == 401
