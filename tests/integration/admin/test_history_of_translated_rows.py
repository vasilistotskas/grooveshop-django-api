"""The admin's history names a row of a page after it was deleted."""

from __future__ import annotations

import pytest
from django.contrib.admin.models import LogEntry
from django.test import Client
from django.urls import reverse
from django.utils.translation import override

from product.factories.product import ProductFactory
from product.models.highlight import ProductHighlight
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import browser_posts
from user.factories import UserAccountFactory


@pytest.mark.django_db
def test_a_highlight_written_in_another_language_is_deleted():
    """The page's tab is Greek and the highlight has English words alone: the
    save answered 500, and nothing of it was kept."""
    product = ProductFactory(num_images=0, num_reviews=0)
    with override("en"):
        row = ProductHighlight.objects.create(product=product, text="Light")
    client = Client(headers={"accept-language": "en"})
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    url = reverse("admin:product_product_change", args=[product.pk])
    page = browser_posts(client.get(url))
    assert page["highlights-0-id"] == [str(row.pk)]

    response = client.post(url, {**page, "highlights-0-DELETE": "on"})

    assert response.status_code == 302
    assert not product.highlights.exists()
    entry = LogEntry.objects.get(object_id=str(product.pk))
    with override("en"):
        assert entry.get_change_message() == (
            "Deleted Product Highlight “Light”."
        )
