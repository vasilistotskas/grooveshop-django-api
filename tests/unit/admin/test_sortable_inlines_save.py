"""A row added to a sortable inline is saved with its position box empty: the
box is hidden and only a drag fills it (``hide_ordering_field``), and
``SortableModel`` numbers a new row itself."""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.test import RequestFactory

from newsletter.admin import CampaignProductInline
from newsletter.models import NewsletterCampaign
from product.admin.product_inlines import (
    ProductHighlightInline,
    ProductRelationInline,
)
from product.factories.product import ProductFactory
from product.models import Product
from user.factories.account import UserAccountFactory
from user.factories.subscription import SubscriptionTopicFactory

pytestmark = pytest.mark.django_db


def _product():
    return ProductFactory(num_images=0, num_reviews=0)


def _campaign():
    return NewsletterCampaign.objects.create(
        name="c", topic=SubscriptionTopicFactory(category="NEWSLETTER")
    )


@pytest.mark.parametrize(
    ("inline_class", "parent", "row"),
    [
        (CampaignProductInline, _campaign, lambda: {"product": _product().pk}),
        (
            ProductRelationInline,
            _product,
            lambda: {"to_product": _product().pk, "relation_type": "similar"},
        ),
        (ProductHighlightInline, _product, lambda: {"text": "Light"}),
    ],
    ids=["campaign-product", "product-relation", "product-highlight"],
)
def test_a_new_row_saves_with_its_position_empty(inline_class, parent, row):
    obj = parent()
    request = RequestFactory().post("/")
    request.user = UserAccountFactory(admin=True)
    parent_model = Product if isinstance(obj, Product) else NewsletterCampaign
    inline = inline_class(parent_model, admin.site)
    formset_class = inline.get_formset(request, obj)
    prefix = formset_class.get_default_prefix()
    data = {
        f"{prefix}-TOTAL_FORMS": "1",
        f"{prefix}-INITIAL_FORMS": "0",
        f"{prefix}-MIN_NUM_FORMS": "0",
        f"{prefix}-MAX_NUM_FORMS": "1000",
        f"{prefix}-0-sort_order": "",
        **{f"{prefix}-0-{name}": value for name, value in row().items()},
    }

    formset = formset_class(data=data, instance=obj)

    assert formset.is_valid(), formset.errors
    [saved] = formset.save()
    assert saved.sort_order == 0
