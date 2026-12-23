"""A product's photo in an email: the one lookup every email that shows
products reads. The templates show it through
``emails/base/_product_photo.html``.
"""

from __future__ import annotations

from collections.abc import Iterable

from core.utils.tenant_urls import (
    email_product_thumbnail_url,
    get_tenant_assets_base_url,
)
from product.models.image import ProductImage


def email_photo_urls(product_ids: Iterable[int]) -> dict[int, str | None]:
    """The email thumbnail URL of each product in *product_ids* that has a
    main image, by product id: one query for the images and one lookup of
    the store's assets host for all of them."""
    main_images = list(
        ProductImage.objects.filter(product_id__in=product_ids, is_main=True)
    )
    if not main_images:
        return {}
    assets_base_url = get_tenant_assets_base_url()
    return {
        image.product_id: email_product_thumbnail_url(
            image.main_image_path, assets_base_url=assets_base_url
        )
        for image in main_images
    }
