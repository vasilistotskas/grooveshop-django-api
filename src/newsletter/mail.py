"""What a campaign's email holds, read when it is rendered: its text in the
recipient's language, its products at their prices of now and its links."""

from __future__ import annotations

from typing import Any
from urllib.parse import (
    parse_qsl,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)

from django.utils import timezone
from django.utils.text import slugify
from djmoney.money import Money
from parler.utils.context import switch_language

from core.utils.html_text import text_with_links
from core.utils.sanitize import has_visible_content, rewrite_urls
from core.utils.tenant_urls import (
    get_tenant_base_url,
    get_tenant_frontend_url,
)
from emails.types import RenderEnv
from newsletter.models import NewsletterCampaign
from order.checkout.attribution import NEWSLETTER_MEDIUM, NEWSLETTER_SOURCE
from product.email_photos import email_photo_urls
from product.models import Product
from tenant import legal_identity
from tenant.membership import bound_tenant


class CampaignTextMissing(ValueError):
    """The campaign has no subject and body in the language asked for."""


def has_text(campaign: NewsletterCampaign, language: str) -> bool:
    """Whether the campaign can be written in *language*: a subject, and a
    body that shows something (an emptied editor saves ``<p></p>``)."""
    if not campaign.has_translation(language):
        return False
    subject, body = (
        campaign.safe_translation_getter(field, language_code=language)
        for field in ("subject", "body")
    )
    return bool(subject and subject.strip()) and has_visible_content(body)


def utm_campaign(campaign: NewsletterCampaign) -> str:
    """The ``utm_campaign`` of the campaign's links: an order that comes from
    one names it (``order.checkout.attribution``), and is found by the id it
    starts with (``OrderQuerySet.from_campaign``)."""
    return f"{campaign.pk or 'sample'}-{slugify(campaign.name, allow_unicode=True)}"


class _StoreLinks:
    """Makes a link absolute, and marks one to the store's own pages as
    coming from this campaign: the same link for every recipient, nothing of
    theirs in it."""

    def __init__(self, campaign: NewsletterCampaign) -> None:
        #: Where a relative address of the body points, as in every email
        #: (``core.utils.sanitize.resolve_relative_urls``).
        self.base = f"{get_tenant_base_url().rstrip('/')}/"
        tenant = bound_tenant()
        domains = (
            tenant.domains.values_list("domain", flat=True) if tenant else ()
        )
        self.hosts = {urlsplit(self.base).netloc, *domains}
        self.utm = {
            "utm_source": NEWSLETTER_SOURCE,
            "utm_medium": NEWSLETTER_MEDIUM,
            "utm_campaign": utm_campaign(campaign),
        }

    def absolute(self, url: str) -> str:
        return urljoin(self.base, url)

    def page(self, url: str) -> str:
        """``url`` absolute and, on one of the store's hosts, tagged."""
        parts = urlsplit(self.absolute(url))
        if parts.scheme not in ("http", "https") or parts.netloc not in (
            self.hosts
        ):
            return urlunsplit(parts)
        query = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key not in self.utm
        ]
        return urlunsplit(
            parts._replace(query=urlencode([*query, *self.utm.items()]))
        )

    def in_body(self, tag: str, url: str) -> str:
        # An image's address is loaded, not visited.
        return self.page(url) if tag == "a" else self.absolute(url)


def _products(campaign: NewsletterCampaign) -> list[Product]:
    """The products the email shows, in the campaign's order: the active,
    not deleted ones, in stock or not. A sample carries its own."""
    if campaign._state.adding:
        return vars(campaign)["sample_products"]
    ids = list(
        campaign.campaign_products.order_by("sort_order", "pk").values_list(
            "product_id", flat=True
        )
    )
    found = {
        product.pk: product
        for product in Product.objects.active()
        .with_translations()
        .filter(pk__in=ids)
    }
    return [found[pk] for pk in ids if pk in found]


def _cards(
    campaign: NewsletterCampaign, links: _StoreLinks, language: str
) -> list[dict[str, Any]]:
    products = _products(campaign)
    photos = email_photo_urls([p.pk for p in products if p.pk is not None])
    cards = []
    for product in products:
        currency = product.price.currency
        if product.effective_price is None:
            raise ValueError(f"Product {product.pk} has no price yet.")
        prior_price = product.announced_prior_price
        product.set_current_language(language)
        cards.append(
            {
                "name": product.safe_translation_getter(
                    "name", any_language=True
                )
                or product.slug,
                "url": links.page(
                    get_tenant_frontend_url(
                        product.storefront_path, language=language
                    )
                ),
                "image_url": photos.get(product.pk),
                "price": Money(product.effective_price, currency),
                "old_price": (
                    None
                    if prior_price is None
                    else Money(prior_price, currency)
                ),
            }
        )
    return cards


def campaign_context(
    campaign: NewsletterCampaign, env: RenderEnv
) -> dict[str, Any]:
    language = env.language
    if not has_text(campaign, language):
        raise CampaignTextMissing(
            f"Campaign {campaign.pk} has no text in {language!r}."
        )
    # Both are read in *language* and left in the reader's own: a page that
    # checks the mail in every language shows them afterwards.
    with (
        switch_language(campaign, language),
        switch_language(campaign.topic, language),
    ):
        return _in_its_language(campaign, language)


def _in_its_language(
    campaign: NewsletterCampaign, language: str
) -> dict[str, Any]:
    links = _StoreLinks(campaign)
    body = rewrite_urls(campaign.body, links.in_body)
    cards = _cards(campaign, links, language)
    identity = legal_identity.merchant_legal_identity()
    return {
        "subject": campaign.subject,
        "preheader": campaign.preheader,
        "body": body,
        "body_text": text_with_links(body),
        "button_url": (
            links.page(campaign.button_url) if campaign.button_url else ""
        ),
        "button_label": campaign.button_label,
        "products": cards,
        "prices_on": timezone.localdate() if cards else None,
        "topic_name": campaign.topic.safe_translation_getter(
            "name", any_language=True
        ),
        "seller_lines": legal_identity.identity_lines(identity),
    }
