"""The admin's history names a row of a page after it was deleted."""

from __future__ import annotations

import pytest
from django.contrib.admin.models import LogEntry
from django.utils.translation import override

from product.factories.attribute import AttributeFactory
from product.factories.product import ProductFactory
from product.models.attribute_value import AttributeValue
from product.models.highlight import ProductHighlight
from tests.utils.admin_pages import open_page, save_page, signed_in


@pytest.mark.django_db
def test_a_highlight_written_in_another_language_is_deleted():
    """The page's tab is Greek and the highlight has English words alone: the
    save answered 500, and nothing of it was kept."""
    product = ProductFactory(num_images=0, num_reviews=0)
    with override("en"):
        row = ProductHighlight.objects.create(product=product, text="Light")
    client = signed_in()
    page = open_page(client, product)
    assert page["highlights-0-id"] == [str(row.pk)]

    response = save_page(client, product, page, highlights__0__DELETE="on")

    assert response.status_code == 302
    assert not product.highlights.exists()
    entry = LogEntry.objects.get(object_id=str(product.pk))
    with override("en"):
        assert entry.get_change_message() == (
            "Deleted Product Highlight “Light”."
        )


@pytest.mark.django_db
def test_an_attribute_value_without_a_text_is_deleted():
    """What "add another value" leaves, saved as it is: its text is written on
    a page of its own."""
    attribute = AttributeFactory()
    AttributeValue.objects.create(attribute=attribute)
    client = signed_in()
    page = open_page(client, attribute)

    response = save_page(client, attribute, page, values__0__DELETE="on")

    assert response.status_code == 302
    assert not attribute.values.exists()
    entry = LogEntry.objects.get(object_id=str(attribute.pk))
    assert "None" not in entry.get_change_message()
