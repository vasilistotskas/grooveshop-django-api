from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core import mail
from djmoney.money import Money

from newsletter.models import CampaignProduct, NewsletterCampaign
from product.factories.image import ProductImageFactory
from product.factories.product import ProductFactory
from product.models import Product
from product.models.image import ProductImage
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import switch_store_settings
from user.factories.subscription import SubscriptionTopicFactory
from user.models.subscription import SubscriptionTopic
from vat.factories import VatFactory

TODAY = date(2026, 3, 14)


@pytest.fixture(autouse=True)
def store(settings):
    """A bound store with the newsletter on, fixed addresses and a clock the
    signed tokens and the prices' date read."""
    settings.NUXT_BASE_URL = "https://shop.example"
    settings.API_BASE_URL = "https://api.shop.example"
    settings.MEDIA_STREAM_BASE_URL = "https://assets.shop.example"
    settings.DEFAULT_FROM_EMAIL = "noreply@platform.test"
    settings.SECRET_KEY = "campaign-secret-key-not-used-anywhere-else"
    settings.EMAIL_HASH_KEY = "campaign-hash-key-not-used-anywhere-else"
    switch_store_settings(NEWSLETTER_ENABLED=True)
    row = store_tenant(
        "acme",
        default_locale="el",
        available_locales=["el", "en"],
        store_name="Acme Gadgets",
        contact_email="owner@store.test",
        owner_email="owner@store.test",
    )
    previous = bind_store_tenant(row)
    with patch("django.utils.timezone.localdate", return_value=TODAY):
        yield row
    unbind_store_tenant(previous)
    mail.outbox.clear()


@pytest.fixture
def topic():
    topic = SubscriptionTopicFactory(
        id=61,
        slug="weekly-news",
        category=SubscriptionTopic.TopicCategory.NEWSLETTER,
    )
    for code, name in (("el", "Εβδομαδιαία νέα"), ("en", "Weekly news")):
        topic.set_current_language(code)
        topic.name = name
        topic.save()
    return topic


def campaign_of(topic, *, languages=("el", "en"), **fields):
    """A campaign written in *languages*."""
    campaign = NewsletterCampaign(
        topic=topic, **{"name": "Spring offers", **fields}
    )
    texts = {
        "el": ("Ανοιξιάτικες προσφορές", "Δείτε τι νέο υπάρχει."),
        "en": ("Spring offers", "See what is new."),
    }
    for code in languages:
        subject, line = texts[code]
        campaign.set_current_language(code)
        campaign.subject = subject
        campaign.preheader = line
        campaign.body = (
            f'<p>{line} <a href="/blog/12/news">Blog</a> '
            '<a href="https://elsewhere.example/a?b=1">Elsewhere</a></p>'
        )
        campaign.button_label = "Shop"
    campaign.save()
    return campaign


def shown_product(
    campaign, product_id: int, *, reduced_from: str | None = None, **fields
):
    """A product on the campaign, named in both languages, with its photo.
    *reduced_from* is the prior price of an announced reduction."""
    product = ProductFactory.create(
        id=product_id,
        slug=f"earbuds-{product_id}",
        num_images=0,
        num_reviews=0,
        price=Money(Decimal("20.00"), "EUR"),
        discount_percent=Decimal(0),
        vat=VatFactory.create(value=Decimal("24.0")),
        stock=5,
        **{"active": True, **fields},
    )
    for code, name in (("el", "Ακουστικά"), ("en", "Earbuds")):
        product.set_current_language(code)
        product.name = f"{name} {product_id}"
        product.save()
    photo = ProductImageFactory(product=product, is_main=True)
    ProductImage.objects.filter(pk=photo.pk).update(
        image=f"uploads/products/earbuds-{product_id}.jpg"
    )
    if reduced_from is not None:
        Product.objects.filter(pk=product.pk).update(
            prior_price=Decimal(reduced_from)
        )
    CampaignProduct.objects.create(campaign=campaign, product=product)
    return product
