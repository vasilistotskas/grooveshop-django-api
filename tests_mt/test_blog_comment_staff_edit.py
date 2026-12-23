"""A store staff member's edit of a customer's comment leaves it published,
even where the two share a primary key.

Staff identities live in the ``public`` schema and customers in the store's,
so the two tables number their rows on their own. The main suite has one
table and cannot hold both rows.
"""

from __future__ import annotations

import secrets
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django_tenants.test.client import TenantClient
from django_tenants.utils import get_public_schema_name, schema_context
from extra_settings.models import Setting

from blog.factories.post import BlogPostFactory
from blog.models.comment import BlogComment
from tenant.enum import StaffTokenScope, TenantMembershipRole
from tenant.models import PlatformStaffToken, UserTenantMembership
from tests.utils.store_settings import switch_store_settings
from user.models import UserAccount

pytestmark = pytest.mark.django_db

MODERATION = "BLOG_COMMENTS_MODERATION_ENABLED"
SHARED_ID = 900_700
PASSWORD = secrets.token_urlsafe(16)


@pytest.fixture(autouse=True)
def _cleanup(mt_tenant):
    yield
    # The rows roll back with the test; the settings cache does not.
    with schema_context(mt_tenant.schema_name):
        Setting.objects.filter(name=MODERATION).delete()


def test_a_staff_edit_leaves_the_customers_comment_published(mt_tenant):
    with schema_context(get_public_schema_name()):
        staff = UserAccount.objects.create_user(
            id=SHARED_ID,
            email="mt-comment-staff@example.com",
            password=PASSWORD,
            is_staff=True,
        )
        UserTenantMembership.objects.create(
            user=staff,
            tenant=mt_tenant,
            role=TenantMembershipRole.OWNER,
            is_active=True,
        )
        instance, token = PlatformStaffToken.objects.create(
            user=staff, expiry=timedelta(hours=1)
        )
        instance.scope = StaffTokenScope.API
        instance.save(update_fields=["scope"])
    with schema_context(mt_tenant.schema_name):
        switch_store_settings(**{MODERATION: True})
        shopper = UserAccount.objects.create_user(
            id=SHARED_ID,
            email="mt-comment-owner@example.com",
            password=PASSWORD,
        )
        post = BlogPostFactory(num_tags=0, num_comments=0, is_published=True)
        comment = BlogComment(user=shopper, post=post, approved=True)
        comment.set_current_language("el")
        comment.content = "Ωραίο"
        comment.save()
    mail.outbox.clear()

    response = TenantClient(mt_tenant).patch(
        reverse("blog-comment-detail", args=[comment.pk]),
        data={"translations": {"el": {"content": "Διορθωμένο"}}},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"StaffBearer {token}",
    )

    assert response.status_code == 200, response.content
    assert response.json()["approved"] is True
    assert mail.outbox == []
