"""What a campaign's email holds, read when it is rendered: its blocks
(``newsletter.blocks``) in the recipient's language, their products at the
prices of now, their coupons and links. The one reading of a campaign for the
preview, the test and the mail."""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import (
    parse_qsl,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)

from django import db
from django.utils import timezone
from django.utils.text import slugify
from djmoney.money import Money
from parler.utils.context import switch_language

from core.utils.html_text import text_with_links
from core.utils.sanitize import rewrite_urls
from core.utils.tenant_urls import (
    email_image_url,
    get_tenant_assets_base_url,
    get_tenant_base_url,
    get_tenant_frontend_url,
)
from emails.types import RenderEnv
from newsletter.blocks import Block, blocks_of, lacking
from newsletter.coupons import coupon_of
from newsletter.models import NewsletterCampaign
from order.checkout.attribution import NEWSLETTER_MEDIUM, NEWSLETTER_SOURCE
from product.email_photos import email_photo_urls
from product.models import Product
from tenant import legal_identity
from tenant.membership import bound_tenant


class CampaignTextMissing(ValueError):
    """The campaign is not written in the language asked for."""


class CouponGone(ValueError):
    """A coupon of the campaign can no longer be used."""


def has_subject(campaign: NewsletterCampaign, language: str) -> bool:
    return campaign.has_translation(language) and bool(
        (
            campaign.safe_translation_getter("subject", language_code=language)
            or ""
        ).strip()
    )


def has_text(campaign: NewsletterCampaign, language: str) -> bool:
    """Whether the campaign can be written in *language*: a subject, and every
    text of every block. One that lacks a text is not sent in it half
    written."""
    return (
        has_subject(campaign, language)
        and bool(campaign.content["blocks"])
        and not any(lacking(campaign.content, language))
    )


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


#: How wide the message's column is, in CSS pixels (``email_base.html``).
COLUMN = 552
#: A product's photo where two stand in a row.
GRID_PHOTO = 240


@dataclass(frozen=True, slots=True)
class _Reading:
    """What every block of one mail is read with."""

    links: _StoreLinks
    language: str


def _heading(block: Block, reading: _Reading) -> dict[str, Any]:
    return {"title": block.text("text", reading.language)}


def _text(block: Block, reading: _Reading) -> dict[str, Any]:
    body = rewrite_urls(
        block.text("body", reading.language), reading.links.in_body
    )
    return {"body": body, "body_text": text_with_links(body)}


def _picture(block: Block, reading: _Reading) -> dict[str, Any]:
    width = min(block.settings["width"], COLUMN)
    height = round(block.settings["height"] * width / block.settings["width"])
    link = block.settings.get("url")
    return {
        "width": width,
        # Twice the pixels, for a dense screen, as far as the file has them.
        "src": email_image_url(
            f"media/{db.connection.schema_name}/{block.settings['image']}",
            width=width * 2,
            height=height * 2,
            assets_base_url=get_tenant_assets_base_url(),
        ),
        "alt": block.text("alt", reading.language),
        "url": reading.links.page(link) if link else "",
    }


def _button(block: Block, reading: _Reading) -> dict[str, Any]:
    return {
        "label": block.text("label", reading.language),
        "url": reading.links.page(block.settings["url"]),
    }


def _products(block: Block, reading: _Reading) -> dict[str, Any] | None:
    """The block's active products in its order, in stock or not."""
    chosen = block.settings["products"]
    found = {
        product.pk: product
        for product in Product.objects.active()
        .with_translations()
        .filter(pk__in=chosen)
    }
    per_row = block.settings.get("per_row", 1)
    photos = (
        email_photo_urls(found)
        if per_row == 1
        else email_photo_urls(found, size=GRID_PHOTO * 2)
    )
    cards = [
        _card(found[pk], photos.get(pk), reading)
        for pk in chosen
        if pk in found
    ]
    if not cards:
        return None
    return {
        "products": cards,
        "rows": [
            cards[first : first + per_row]
            for first in range(0, len(cards), per_row)
        ],
        "per_row": per_row,
        "photo_size": GRID_PHOTO,
        "prices_on": timezone.localdate(),
    }


def _card(
    product: Product, photo: str | None, reading: _Reading
) -> dict[str, Any]:
    if product.effective_price is None:
        raise ValueError(f"Product {product.pk} has no price yet.")
    currency = product.price.currency
    prior_price = product.announced_prior_price
    product.set_current_language(reading.language)
    return {
        "name": product.safe_translation_getter("name", any_language=True)
        or product.slug,
        "url": reading.links.page(
            get_tenant_frontend_url(
                product.storefront_path, language=reading.language
            )
        ),
        "image_url": photo,
        "price": Money(product.effective_price, currency),
        "old_price": (
            None if prior_price is None else Money(prior_price, currency)
        ),
        "per_unit": product.price_per_unit_at(
            product.effective_price, prior_price
        ),
    }


def _coupon(block: Block, reading: _Reading) -> dict[str, Any] | None:
    """The offer's name, code and conditions. No price: what a code takes off is the
    basket's to say (``docs/newsletter.md``)."""
    coupon = coupon_of(block.settings["promotion"])
    now = timezone.now()
    if _BATCH.get() is not None and (
        coupon is None or not coupon.holds(now, now)
    ):
        raise CouponGone(f"Offer {block.settings['promotion']}")
    if coupon is None:
        return None
    return {
        "name": coupon.name(reading.language),
        "code": coupon.code,
        "last_day": coupon.last_day,
        "conditions": coupon.conditions(),
        "terms_url": reading.links.page(
            get_tenant_frontend_url("/offers", language=reading.language)
        ),
    }


def _line(block: Block, reading: _Reading) -> dict[str, Any]:
    return {}


#: What each type shows; None for nothing.
_READERS: dict[str, Callable[[Block, _Reading], dict[str, Any] | None]] = {
    "heading": _heading,
    "text": _text,
    "picture": _picture,
    "button": _button,
    "products": _products,
    "coupon": _coupon,
    "line": _line,
}


def _shown(
    content: Mapping[str, Any], reading: _Reading
) -> list[dict[str, Any]]:
    """What each block shows, with its templates. One that is not filled in,
    or has nothing left to show, is left out."""
    shown = []
    for block in blocks_of(content):
        if block.is_empty:
            continue
        found = _READERS[block.type.name](block, reading)
        if found is not None:
            templates = f"emails/newsletter/blocks/{block.type.name}"
            shown.append(
                {
                    **found,
                    "html_template": f"{templates}.html",
                    "text_template": f"{templates}.txt",
                }
            )
    return shown


#: What the mails of the batch being built share, by campaign and language.
_BATCH: ContextVar[dict[tuple[int, str], dict[str, Any]] | None] = ContextVar(
    "newsletter_batch", default=None
)


@contextmanager
def one_batch() -> Generator[None]:
    """The mails built inside are one batch. What a campaign holds is read
    once for each language, since only the unsubscribe link differs between
    its readers; and a coupon that can no longer be used stops the batch
    (:class:`CouponGone`), where a preview goes on without it."""
    token = _BATCH.set({})
    try:
        yield
    finally:
        _BATCH.reset(token)


def campaign_context(
    campaign: NewsletterCampaign, env: RenderEnv
) -> dict[str, Any]:
    batch = _BATCH.get()
    if batch is None:
        return _read(campaign, env.language)
    key = (campaign.pk, env.language)
    if key not in batch:
        batch[key] = _read(campaign, env.language)
    return batch[key]


def _read(campaign: NewsletterCampaign, language: str) -> dict[str, Any]:
    if not has_text(campaign, language):
        raise CampaignTextMissing(
            f"Campaign {campaign.pk} is not written in {language!r}."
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
    return {
        "subject": campaign.subject,
        "preheader": campaign.preheader,
        "blocks": _shown(
            campaign.content,
            _Reading(links=_StoreLinks(campaign), language=language),
        ),
        "topic_name": campaign.topic.safe_translation_getter(
            "name", any_language=True
        ),
        "seller_lines": legal_identity.identity_lines(
            legal_identity.merchant_legal_identity()
        ),
    }
