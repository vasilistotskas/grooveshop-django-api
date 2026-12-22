"""The cart app's throttles, built on ``core.api.throttling`` (its
module docstring says what each one does while Redis is unreachable), and
the agent gateway's budgets per cart or order (``GatewayIdentMixin``),
which the order and gift-card throttles use too."""

from __future__ import annotations

import hmac
from typing import ClassVar

from django.conf import settings

from cart.agent_token import existing_gateway_subject
from core.api.throttling import (
    AnonIpRateThrottle,
    ResilientThrottleMixin,
    UserIdRateThrottle,
    UserOrIpRateThrottle,
)


def _gateway_ident(request, *, order: bool = False) -> str | None:
    """The cart or order to throttle on when the agent gateway calls.

    The gateway authenticates itself with the ``X-Internal-Gateway``
    shared secret (its ``INTERNAL_EVENTS_SECRET``). Returns ``None`` —
    meaning "throttle normally", on the address — unless the secret is
    configured, matches, and the request names what it acts on and that
    exists in this store: a cart (a cart token, or ``X-Cart-Id``) or, for
    the payment calls that ask with ``order``, only the order the route
    authorizes (its ``pk`` with that order's ``?uuid=``; cart headers are
    not read, so they cannot give an order a fresh budget, and a payment
    route without an order, the gift-card purchase, keeps the address).
    A cart token and an order uuid both open what they name, so neither
    is ever kept in a key. What counts as existing, and how each id is
    read, is
    ``cart.agent_token.existing_gateway_subject``: an id that names nothing
    must not open a budget of its own, or a client making ids up would
    never meet a limit.

    Settled once per request: every throttle of the view asks.
    """
    secret = settings.AGENT_GATEWAY_INTERNAL_SECRET
    provided = request.headers.get("X-Internal-Gateway", "")
    if not secret or not provided:
        return None
    # Bytes, not str: `compare_digest` raises TypeError on non-ASCII
    # str, and header bytes reach here latin-1-decoded, so a single
    # high byte would 500 this request instead of throttling it.
    if not hmac.compare_digest(
        provided.encode("utf-8", "surrogateescape"),
        secret.encode("utf-8", "surrogateescape"),
    ):
        return None
    settled = getattr(request, "_gateway_idents", None)
    if settled is None:
        settled = request._gateway_idents = {}
    if order not in settled:
        settled[order] = existing_gateway_subject(request, order=order)
    return settled[order]


class GatewayIdentMixin(ResilientThrottleMixin):
    """Identify a request the agent gateway authenticates by what it names.

    Every buyer an AI platform serves reaches Django through the gateway
    from the platform's address, so the per-address identity would put
    them all in one budget. A request carrying the gateway's secret and
    a cart or an order is identified by it instead (``_gateway_ident``),
    so one cart or order still cannot exceed the rate; everyone else
    keeps the proven visitor. DRF asks ``get_ident`` only for a caller
    who is not signed in, so a signed-in agent is keyed on its account.

    Only a cart or order that exists earns the key, never a bare id
    (``_gateway_ident``). A throttle that guards the payment calls sets
    ``gateway_names_order``, which cart routes never do: it is keyed on
    the order the route authorizes alone, never on a cart, and on the
    address where the route names no order (the gift-card purchase).

    The rule lives here, once, for both halves of a pair
    (``GatewayAnonThrottle`` and ``GatewayUserRateThrottle``),
    for ``GiftCardCodeThrottle`` and for ``CouponApplyThrottle``.
    """

    gateway_names_order: ClassVar[bool] = False

    def get_ident(self, request) -> str:
        if ident := _gateway_ident(request, order=self.gateway_names_order):
            return f"gw:{ident}"
        return super().get_ident(request)


class GatewayAnonThrottle(GatewayIdentMixin, AnonIpRateThrottle):
    """The anonymous half of an Anon/User pair, keyed on the cart or order
    when the agent gateway asks (``GatewayIdentMixin``), else on the
    visitor.

    Anonymous only, as its parent: a gateway request signed in as an
    account (a linked agent) is throttled by the user budget alone.
    """


class GatewayUserRateThrottle(GatewayIdentMixin, UserIdRateThrottle):
    """The signed-in half of an Anon/User pair: keyed on the account, and
    on the cart or order an anonymous agent-gateway request names
    (``GatewayIdentMixin``)."""


class CartMutationThrottle(GatewayUserRateThrottle):
    scope = "cart_mutation"


class CartAgentTokenThrottle(UserIdRateThrottle):
    """Minting hands out a credential for the shopper's cart."""

    scope = "cart_agent_token"
    fail_closed = True


class CartMutationAnonThrottle(GatewayAnonThrottle):
    scope = "cart_mutation_anon"


class CartQuoteThrottle(UserIdRateThrottle):
    """``POST /cart/quote`` for a signed-in shopper.

    A read a checkout repeats on every change and a platform polls, so
    it has a budget of its own: quotes cannot spend the cart's write
    budget (``cart_mutation``), nor writes the quotes'.

    Signed-in callers only. DRF's ``UserRateThrottle`` keys an anonymous
    request on its address, which would put every guest the agent
    gateway quotes for in one budget beside their per-cart one;
    ``CartQuoteAnonThrottle`` is the guests' budget.
    """

    scope = "cart_quote"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return None
        return super().get_cache_key(request, view)


class CartQuoteAnonThrottle(GatewayAnonThrottle):
    """``POST /cart/quote`` for a guest, keyed per cart when the agent
    gateway asks (it quotes on every render of an open checkout)."""

    scope = "cart_quote_anon"


class CouponApplyThrottle(GatewayIdentMixin, UserOrIpRateThrottle):
    """Tight per-caller throttle for coupon application — the endpoint is a
    brute-forceable code oracle (valid/invalid distinguishes codes).

    Behind the verified gateway secret the caller is the cart the request
    names, when that cart exists (``GatewayIdentMixin``, as
    ``GiftCardCodeThrottle``): the UCP and ACP coupon calls of every buyer
    of a platform arrive from the platform's address, so per address one
    buyer's attempts would spend everyone's. Guessing stays bounded: a
    request that names no cart, a cart that does not exist (the apply
    creates one) or no secret is keyed on the address as before, and a
    cart is minted by a cart write, which is budgeted per address.
    """

    scope = "coupon_apply"
    fail_closed = True


class CheckoutReminderThrottle(UserOrIpRateThrottle):
    """Per-visitor budget for the checkout's marketing box, which has the
    store write to whatever address it is given: the newsletter form's rate,
    in a budget of its own so that neither spends the other's."""

    scope = "checkout_reminder"
    fail_closed = True
