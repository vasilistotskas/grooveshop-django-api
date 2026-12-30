"""Each store holds its blog comments by its own switch.

``BLOG_COMMENTS_MODERATION_ENABLED`` is a row in the store's schema. The
main suite runs every app's tables in ``public``, where two stores share
one row and cannot choose differently.
"""

from __future__ import annotations

import secrets

import pytest
from django.urls import reverse
from django_tenants.test.client import TenantClient
from django_tenants.utils import schema_context
from extra_settings.models import Setting

from blog.factories.post import BlogPostFactory
from tests.utils.login import signed_in_token
from tests.utils.store_settings import switch_store_settings
from user.models import UserAccount

pytestmark = pytest.mark.django_db

MODERATION = "BLOG_COMMENTS_MODERATION_ENABLED"
PASSWORD = secrets.token_urlsafe(16)


@pytest.fixture(autouse=True)
def _cleanup(mt_tenant, mt_tenant_b):
    yield
    # The rows roll back with the test; the settings cache does not.
    for tenant in (mt_tenant, mt_tenant_b):
        with schema_context(tenant.schema_name):
            Setting.objects.filter(name=MODERATION).delete()


def _comment_as_a_shopper_of(tenant) -> bool:
    """A new comment's ``approved``, posted on that store's host."""
    with schema_context(tenant.schema_name):
        shopper = UserAccount.objects.create_user(
            email="mt-comment-shopper@example.com", password=PASSWORD
        )
        _instance, token = signed_in_token(shopper)
        post = BlogPostFactory(num_tags=0, num_comments=0, is_published=True)

    response = TenantClient(tenant).post(
        reverse("blog-comment-list"),
        data={"post": post.pk, "translations": {"el": {"content": "Ωραίο"}}},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 201, response.content
    return response.json()["approved"]


def test_one_stores_switch_does_not_hold_anothers_comments(
    mt_tenant, mt_tenant_b
):
    with schema_context(mt_tenant.schema_name):
        switch_store_settings(**{MODERATION: True})

    assert _comment_as_a_shopper_of(mt_tenant) is False
    assert _comment_as_a_shopper_of(mt_tenant_b) is True
