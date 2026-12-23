"""The cart emails: their types, builders and samples.

The reminder to a customer who left the checkout and never ordered, and the
email that tells a guest first that they agreed to it.
``emails.EmailsConfig`` imports this module at boot;
``cart.checkout_reminder`` decides who may get the reminder and when it is due,
``cart.consent_notice`` the same for the other.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from django.conf import settings
from django.db.models import Exists, OuterRef
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop

from cart.checkout_reminder import offered_lines, reminder_recipient
from cart.consent_notice import ConsentNotice
from cart.models import Cart, CartItem, CheckoutVisit
from cart.reminder_switch import (
    NOTICE_EMAIL,
    REMINDER_EMAIL,
    reminders_are_sent,
)
from core.utils.tenant_urls import get_tenant_frontend_url
from emails import optout
from emails.declare import customer_email, marketing_email
from emails.gates import FeatureGate, Gate
from emails.recipients import Recipient
from emails.registry import registry
from emails.types import MarketingBasis, RenderEnv
from page_config.legal_documents import LEGAL_ROUTE_BY_SLUG
from product.email_photos import email_photo_urls
from product.models import Product
from product.models.image import ProductImage
from tenant.credentials import tenant_site_name
from user.models import UserAccount

SAMPLE_CART_UUID = UUID("00000000-0000-4000-8000-000000000001")
SAMPLE_NAMES = ("Wireless headphones", "USB-C cable")
SAMPLE_QUANTITIES = (1, 2)


def _lines(cart: Cart) -> list[CartItem]:
    """The lines the shopper can still order, read NOW, in the active
    language. A sample carries its own lines."""
    if cart._state.adding:
        return vars(cart)["sample_items"]
    return offered_lines(cart)


def _items(cart: Cart) -> list[dict[str, Any]]:
    """What the email prints of each line. ``image_url`` is ``None`` for a
    product without a main image, and for a sample's made-up one."""
    lines = _lines(cart)
    photos = email_photo_urls(
        [line.product_id for line in lines if line.product_id is not None]
    )
    return [
        {
            "product": line.product,
            "quantity": line.quantity,
            "image_url": photos.get(line.product_id),
        }
        for line in lines
    ]


def _checkout_abandoned(cart: Cart, env: RenderEnv) -> dict[str, Any]:
    return {
        "site_name": tenant_site_name(),
        "cart": cart,
        "items": _items(cart),
        **(
            _account_links(cart, env)
            if cart.user_id is not None
            else _guest_links(cart, env)
        ),
    }


def _account_links(cart: Cart, env: RenderEnv) -> dict[str, str]:
    """The recovery page asks an account holder to sign in and forwards to
    /cart, which shows the cart of whoever signed in: the uuid in the link
    opens nothing."""
    return {
        "cart_url": get_tenant_frontend_url(
            f"/cart/recover/{cart.uuid}", language=env.language
        ),
        "preferences_url": get_tenant_frontend_url(
            "/account/subscriptions/", language=env.language
        ),
    }


def _guest_links(cart: Cart, env: RenderEnv) -> dict[str, str]:
    """A guest has no account to sign in to: the page takes the cart back by
    its uuid, which names a guest's cart only (``X-Cart-Id``,
    ``CartService.get_existing_cart``), and the way out of the reminders is
    the unsubscribe page."""
    return {
        "cart_url": get_tenant_frontend_url(
            f"/cart/restore/{cart.uuid}", language=env.language
        ),
        "unsubscribe_url": optout.confirm_url(
            env.recipient.address,
            registry.get(REMINDER_EMAIL),
            language=env.language,
        ),
    }


def _recipients(cart: Cart) -> list[Recipient]:
    recipient = reminder_recipient(cart)
    return [] if recipient is None else [recipient]


def _made_up_product(name: str) -> Product:
    product = Product()
    for code, _label in settings.LANGUAGES:
        product.set_current_language(code)
        product.name = name
    return product


def _sample_products() -> list[Product]:
    """Up to two active products of the store, so its owner sees the email
    with their own: those with a main image first, then the newest. Made-up
    ones for a store that has none."""
    main_images = ProductImage.objects.filter(
        product=OuterRef("pk"), is_main=True
    )
    return list(
        Product.objects.active()
        .with_translations()
        .order_by(Exists(main_images).desc(), "-pk")[: len(SAMPLE_QUANTITIES)]
    ) or [_made_up_product(name) for name in SAMPLE_NAMES]


def _sample_cart(env: RenderEnv) -> Cart:
    lines = []
    for product, quantity in zip(
        _sample_products(), SAMPLE_QUANTITIES, strict=False
    ):
        product.set_current_language(env.language)
        lines.append(CartItem(product=product, quantity=quantity))
    cart = Cart(
        uuid=SAMPLE_CART_UUID,
        user=UserAccount(
            id=12345,
            email=env.recipient.address,
            first_name="Maria",
            language_code=env.language,
        ),
    )
    vars(cart)["sample_items"] = lines
    return cart


marketing_email(
    REMINDER_EMAIL,
    # An account's: a guest gets one only by asking, which their recipient
    # says (``Recipient.consented``).
    basis=MarketingBasis.EXISTING_CUSTOMER,
    title=_("Abandoned checkout reminder"),
    description=_(
        "Sent to a shopper who left the checkout without ordering, at the "
        "hours the store set. Only to a customer who has bought from the "
        "store, or to a guest who ticked the box at the checkout."
    ),
    area="orders",
    templates="emails/cart/checkout_abandoned",
    subject=gettext_noop("Did you forget something? — {site_name}"),
    build_context=_checkout_abandoned,
    sample=_sample_cart,
    recipients=_recipients,
    list_id="abandoned-cart",
    # A store without customer accounts reminds its guests:
    # ``reminder_recipient`` leaves its accounts out.
    gates=(FeatureGate(feature="cart", label=_("Cart feature")),),
)


@dataclass(frozen=True, kw_only=True)
class RemindersGate(Gate):
    """The store reminds shoppers who leave the checkout at all: it set hours
    for it, its cart is on and it did not switch the reminder off."""

    def is_open(self) -> bool:
        return reminders_are_sent()


def _reminder_consent_notice(
    notice: ConsentNotice, env: RenderEnv
) -> dict[str, Any]:
    return {
        "site_name": tenant_site_name(),
        "consented_at": notice.visit.consented_at,
        "reminders": notice.reminders,
        "days": notice.days,
        "withdraw_url": optout.confirm_url(
            env.recipient.address,
            registry.get(REMINDER_EMAIL),
            language=env.language,
        ),
        "privacy_url": get_tenant_frontend_url(
            LEGAL_ROUTE_BY_SLUG["privacy"], language=env.language
        ),
    }


def _sample_notice(env: RenderEnv) -> ConsentNotice:
    return ConsentNotice(
        visit=CheckoutVisit(
            email=env.recipient.address,
            language=env.language,
            consented_at=datetime(2026, 3, 14, 10, 30, tzinfo=UTC),
            told_hours=[1, 24],
        ),
    )


# Not marketing, and required: the reminders to guests are lawful only after
# it, so a store that sends them cannot switch it off alone. The gate stops it
# with them.
customer_email(
    NOTICE_EMAIL,
    title=_("Notice of consent to checkout reminders"),
    description=_(
        "Sent once to a guest who ticked the box for reminders at the "
        "checkout and left without ordering, before any reminder. It says "
        "that this consent was given and has a link that withdraws it. The "
        "law asks for it, so it cannot be switched off while the store sends "
        "reminders."
    ),
    area="orders",
    templates="emails/cart/reminder_consent_notice",
    subject=gettext_noop(
        "This address was given for cart reminders — {site_name}"
    ),
    build_context=_reminder_consent_notice,
    sample=_sample_notice,
    recipients=ConsentNotice.recipients,
    list_id="cart-reminder-consent",
    unsubscribes_from=REMINDER_EMAIL,
    gates=(RemindersGate(label=_("Checkout reminders")),),
)
