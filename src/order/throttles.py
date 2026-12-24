"""The order app's throttles, built on ``core.api.throttling`` (its
module docstring says what each one does while Redis is unreachable)."""

from __future__ import annotations

from cart.throttles import GatewayAnonThrottle, GatewayUserRateThrottle
from core.api.throttling import UserOrIpRateThrottle, VisitorRateThrottle


class PaymentAttemptThrottle(GatewayUserRateThrottle):
    scope = "payment"
    fail_closed = True
    gateway_names_order = True


class PaymentAttemptAnonThrottle(GatewayAnonThrottle):
    """Starting a payment, keyed per order when the agent gateway asks for
    the link it needs right after placing an online order (the order the
    route authorizes, never a cart: ``GatewayIdentMixin``)."""

    scope = "payment_anon"
    fail_closed = True
    gateway_names_order = True


class OrderCreateThrottle(GatewayUserRateThrottle):
    scope = "order_create"
    fail_closed = True


class OrderCreateAnonThrottle(GatewayAnonThrottle):
    """Anonymous checkout is a stock- and money-moving endpoint.

    Creating an order reserves or decrements stock, can mint a courier
    voucher and can open a provider payment session, all before anyone
    has authenticated. The global anon budget is a day-scale ceiling and
    does not bound a burst. An order the agent gateway places is
    budgeted per cart (``GatewayAnonThrottle``), like its cart writes.
    """

    scope = "order_create_anon"
    fail_closed = True


class VivaReturnThrottle(UserOrIpRateThrottle):
    """Per-caller throttle for the anonymous Viva hosted-checkout return
    resolver. The global anon limit (100k/day) is far too loose for an
    AllowAny lookup that echoes order id/uuid/status — cap it tightly."""

    scope = "viva_return"
    fail_closed = True


class OrderSpecimenThrottle(UserOrIpRateThrottle):
    """Per-caller throttle for the demo store's specimen receipt, which
    renders a PDF with WeasyPrint on the request worker for every call:
    CPU-heavy, and the shared demo logins make the caller an easy
    amplifier."""

    scope = "order_specimen"
    fail_closed = True


class OrderLookupThrottle(VisitorRateThrottle):
    """Per-caller budget for ``POST /order/lookup`` and the withdrawal
    function: ``POST /order/withdrawal/lookup``, ``POST /order/withdrawal``
    and the two of a gift card purchase (``POST
    /giftcard/withdrawal/lookup``, ``POST /giftcard/withdrawal``). A number
    and an email that open an order or a purchase tell that this person
    bought here, so they all draw on one bucket.

    Keyed on the visitor (``get_ident``: the proven address, an IPv6
    caller by its /64), signed in or not: none of them needs an
    account, and keyed on the account each new one would be a fresh
    budget. Never on the order a gateway call names: a budget per order
    would let one caller try a known email against every order number. An
    AI platform's buyers share its address and so its budget; the chat's
    shopper is relayed as the proven visitor.
    """

    scope = "order_lookup"
    fail_closed = True
