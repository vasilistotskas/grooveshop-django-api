"""The cart email: its type, builder and sample.

The reminder to a customer who left the checkout and never ordered.
``emails.EmailsConfig`` imports this module at boot;
``cart.checkout_reminder`` decides who may get it and when it is due.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop

from cart.checkout_reminder import offered_lines, reminder_recipient
from cart.models import Cart, CartItem
from cart.reminder_switch import REMINDER_EMAIL
from core.utils.tenant_urls import get_tenant_frontend_url
from emails import optout
from emails.declare import marketing_email
from emails.gates import FeatureGate
from emails.recipients import Recipient
from emails.registry import registry
from emails.types import MarketingBasis, RenderEnv
from product.models import Product
from tenant.credentials import tenant_site_name
from user.models import UserAccount

SAMPLE_CART_UUID = UUID("00000000-0000-4000-8000-000000000001")


def _lines(cart: Cart):
    """The lines the shopper can still order, read NOW, in the active
    language. A sample carries its own lines."""
    if cart._state.adding:
        return vars(cart)["sample_items"]
    return offered_lines(cart)


def _checkout_abandoned(cart: Cart, env: RenderEnv) -> dict[str, Any]:
    return {
        "site_name": tenant_site_name(),
        "cart": cart,
        "items": _lines(cart),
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


def _sample_cart(env: RenderEnv) -> Cart:
    lines = []
    for name, quantity in (("Wireless headphones", 1), ("USB-C cable", 2)):
        product = Product()
        for code, _label in settings.LANGUAGES:
            product.set_current_language(code)
            product.name = name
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
        "store or is subscribed to its newsletter, or to a guest who ticked "
        "the box at the checkout."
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
