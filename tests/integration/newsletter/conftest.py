from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting

from newsletter import sending
from newsletter.blocks import new_block
from newsletter.models import (
    CampaignRecipient,
    NewsletterCampaign,
)
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models import Order
from product.factories.image import ProductImageFactory
from product.factories.product import ProductFactory
from product.models import Product
from product.models.image import ProductImage
from tenant.enum import TenantMembershipRole
from tests.integration.newsletter.provider import ADA, BOB, CY, Resend
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)
from user.factories.subscription import (
    SubscriptionTopicFactory,
    UserSubscriptionFactory,
)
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


@pytest.fixture(autouse=True)
def queued():
    """The runs of the sender that were queued: ``(campaign, step)`` and the
    delay. The suite runs a task where it is queued, so without this Send
    would send the whole campaign before it returns."""
    runs: list[tuple[list[int], float]] = []

    def record(*, args, countdown, **options):
        runs.append((args, countdown))

    with patch(
        "newsletter.tasks.send_campaign_batch.apply_async", side_effect=record
    ):
        yield runs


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


def campaign_of(
    topic, *, languages=("el", "en"), button_url="", body=None, **fields
):
    """A campaign written in *languages*: a text, and a button when it has an
    address. *body* is the text in each of them, else one with two links."""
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
    if "content" not in fields:
        blocks = [
            new_block(
                "text",
                texts={
                    code: {
                        "body": body
                        if body is not None
                        else f'<p>{texts[code][1]} <a href="/blog/12/news">'
                        'Blog</a> <a href="https://elsewhere.example/a?b=1">'
                        "Elsewhere</a></p>"
                    }
                    for code in languages
                },
            )
        ]
        if button_url:
            blocks.append(
                new_block(
                    "button",
                    settings={"url": button_url},
                    texts={code: {"label": "Shop"} for code in languages},
                )
            )
        campaign.content = {"blocks": blocks}
    campaign.save()
    return campaign


def show_products(campaign, *products, per_row=1) -> None:
    """Show *products* after the campaign's text, with those already there."""
    blocks = campaign.content["blocks"]
    for block in blocks:
        if block["type"] == "products@1":
            block["settings"]["products"] += [each.pk for each in products]
            break
    else:
        blocks.insert(
            1,
            new_block(
                "products",
                settings={
                    "products": [each.pk for each in products],
                    "per_row": per_row,
                },
            ),
        )
    campaign.save()


@pytest.fixture
def offers_on(store):
    """The store has offers: its plan allows them and it switched them on.
    First of all, since that moves every price."""
    store.promotions_enabled = True
    store.save()
    switch_store_settings(PROMOTIONS_ENABLED=True)


def seen_now(topic) -> str:
    """What the page of the topic's newest campaign carries, opened now."""
    newest = topic.campaigns.order_by("pk").last()
    return newest.updated_at.isoformat() if newest else ""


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
    show_products(campaign, product)
    return product


def legal_details() -> None:
    """What every newsletter must say about its sender."""
    for key, value in {
        "INVOICE_SELLER_NAME": "Acme",
        "INVOICE_SELLER_ADDRESS_LINE_1": "Ermou 1",
        "INVOICE_SELLER_CITY": "Athens",
        "INVOICE_SELLER_POSTAL_CODE": "10563",
        "INVOICE_SELLER_VAT_ID": "123456789",
        "INVOICE_SELLER_TAX_OFFICE": "Athens",
        "INVOICE_SELLER_LEGAL_FORM": "IKE",
        "INVOICE_SELLER_REGISTRATION_NUMBER": "1",
        "INVOICE_SELLER_PHONE": "2100000000",
        "INVOICE_SELLER_EMAIL": "seller@store.test",
        "INVOICE_SELLER_COUNTRY": "GR",
        "INVOICE_SELLER_BUSINESS_ACTIVITY": "Retail",
    }.items():
        Setting.objects.update_or_create(
            name=key, defaults={"value_type": "string", "value_string": value}
        )


@pytest.fixture
def sender(store):
    """A store that may send: its legal details, and a domain of its own."""
    legal_details()
    store.from_email = "news@acme.example"
    store.from_email_verified = True
    store.save()
    return store_staff(store, TenantMembershipRole.OWNER)


def subscriber(topic, email: str, **fields):
    """A guest who confirmed *topic*."""
    return UserSubscriptionFactory(
        **{
            "user": None,
            "email": email,
            "topic": topic,
            "language": "el",
            "confirmed_at": timezone.now(),
            **fields,
        }
    )


def started(topic, staff, **fields) -> NewsletterCampaign:
    """A campaign on *topic* that somebody pressed Send on."""
    campaign = campaign_of(topic, **fields)
    return sending.start(campaign.pk, staff=staff, seen=campaign.updated_at)


def outcomes(campaign) -> dict[str, str]:
    """What became of each recipient, by the address of the subscription they
    were written down for (or their row's pk, when it is gone)."""
    return {
        (
            row.subscription.recipient_email
            if row.subscription
            else str(row.pk)
        ): f"{row.status}:{row.skip_reason}" if row.skip_reason else row.status
        for row in CampaignRecipient.objects.filter(
            campaign=campaign
        ).select_related("subscription__user")
    }


@pytest.fixture
def clock():
    """The time, moved by hand: 14 March 2026, 12:00 in Athens."""

    class Clock:
        now = datetime(2026, 3, 14, 10, 0, tzinfo=UTC)

    with (
        patch("django.utils.timezone.now", lambda: Clock.now),
        patch(
            "django.utils.timezone.localdate",
            lambda *args: timezone.localtime(Clock.now).date(),
        ),
    ):
        yield Clock


@pytest.fixture
def resend(settings, store, sender, clock):
    settings.EMAIL_TRANSPORT = "resend"
    store.resend_api_key = "re_store"
    store.save()
    set_store_setting_int("NEWSLETTER_DAILY_LIMIT", 0)
    provider = Resend()
    with patch("emails.resend.requests.post", provider.post):
        yield provider


@pytest.fixture
def three(topic):
    return [subscriber(topic, address) for address in (ADA, BOB, CY)]


def order(email: str, *, user=None, on="2026-06-15", **fields) -> Order:
    """A paid order, placed at noon of *on* in the store's time."""
    placed = OrderFactory.create(
        **{
            "email": email,
            "user": user,
            "status": OrderStatus.COMPLETED,
            "payment_status": PaymentStatus.COMPLETED,
            "num_order_items": 0,
            **fields,
        }
    )
    moment = datetime.fromisoformat(on if "T" in on else f"{on}T12:00")
    Order.objects.filter(pk=placed.pk).update(
        created_at=timezone.make_aware(moment), email=email
    )
    return placed
