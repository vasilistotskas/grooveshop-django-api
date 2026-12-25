"""What counts as a use of a row that an undo would remove."""

from __future__ import annotations

from django.db import models

from product.catalogue import uses
from product.models import (
    Attribute,
    AttributeValue,
    Brand,
    Product,
    ProductCategory,
    ProductVariantGroup,
)
from tag.models.tag import Tag

MODELS = (
    Attribute,
    AttributeValue,
    Brand,
    Product,
    ProductCategory,
    ProductVariantGroup,
    Tag,
)


def pointing_at(*targets: type[models.Model]) -> set[str]:
    return {
        f"{relation.related_model._meta.label_lower}.{relation.field.name}"
        for target in targets
        for relation in target._meta.get_fields(include_hidden=True)
        if isinstance(relation, models.ManyToOneRel)
    }


def test_every_part_that_goes_with_its_row_points_at_one():
    """A name that is spelt wrong, or moved, would be a use again."""
    assert uses._OWN <= pointing_at(*MODELS)


def test_what_a_customer_or_the_staff_hang_on_a_product_is_a_use():
    assert {
        "order.orderitem.product",
        "order.stockreservation.product",
        "cart.cartitem.product",
        "product.productreview.product",
        "product.productfavourite.product",
        "product.productalert.product",
        "product.productimage.product",
        "product.productrelation.from_product",
        "product.productrelation.to_product",
        "b2b.pricelistitem.product",
        "newsletter.newslettercampaign_shown_products.product",
        "promotion.promotion_products.product",
        "promotion.promotion_excluded_products.product",
        "promotion.promotion_get_products.product",
    } <= pointing_at(Product) - uses._OWN
