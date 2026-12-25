"""Throttles, and what each one does while Redis is unreachable.

Every throttle keeps its request history in Redis. The default cache
fails open (``core.cache_backend.CustomCache``): during an outage a read is a
miss and a write does nothing, so a throttle reading through it would
see no history and allow everything. For the day-scale ``anon`` /
``user`` browsing budgets that is right — a Redis blip must not take the
storefront API down.

It is wrong for the scopes that guard something. So every throttle
uses ``ResilientThrottleMixin``: its keys live under
``core.cache_backend.STRICT_NAMESPACE``, which the cache never fails open on,
and the class decides what an outage means with ONE attribute,
``fail_closed``:

- ``fail_closed = True`` — REFUSE: the cache's error goes on to
  ``core.middleware.strict_cache``, which answers 503
  ``temporarily_unavailable`` (the rule beside
  ``core.cache_backend.STRICT_KEY_PREFIXES``), logged at ERROR once per burst.
  Not a 429: the caller sent nothing too many, and with no history there
  is no honest ``Retry-After``. Which scopes: the endpoint is a secret
  or existence oracle (coupon, gift card, order lookup, staff login),
  moves money or stock (order create, payment), makes us send email to
  an address the caller chooses (newsletter), stores the caller's
  uploads (contact attachments), spends a third party's budget on the
  caller's behalf (VIES, the ACS and BoxNow partner APIs), or lets an AI
  app write to a store (``agent.throttles.StaffAgentWriteThrottle``).
- ``fail_closed = False`` — ALLOW and log at WARNING, once per burst:
  every other scope (browsing, search, cart edits, analytics events,
  messages to the store's own inbox).

Every throttle is built on the classes here, the ``anon``/``user`` budgets
too (``AnonIpRateThrottle``, ``UserBudgetThrottle``): DRF's own classes key
an anonymous caller on ``get_ident``, Traefik's peer, which many visitors
share (``docs/client-ip.md``). ``ResilientThrottleMixin.get_ident`` is the
proven visitor instead, and no module outside this one imports
``rest_framework.throttling`` (``tests/unit/core/test_throttle_outage.py``).
A throttle one app uses lives in that app's ``throttles`` module; the ones
here are the bases and those several apps share (view counts, staff
login). The agent gateway's budgets per cart or order
(``GatewayIdentMixin`` and its pair) live in ``cart.throttles``: what a
gateway call names is a cart or the order made from one.
"""

import logging
from typing import ClassVar, cast

from rest_framework.throttling import (
    AnonRateThrottle,
    ScopedRateThrottle,
    SimpleRateThrottle,
    UserRateThrottle,
)

from core.cache_backend import REDIS_UNAVAILABLE, STRICT_NAMESPACE, BurstLogger
from core.client_ip import client_ip_or_peer, rate_limit_network

logger = logging.getLogger(__name__)

_denied_while_unavailable = BurstLogger(
    "Throttle %s DENIED requests: Redis unavailable, and this scope fails "
    "closed: %s (%s similar denial(s) suppressed in the last %ss)",
    level=logging.ERROR,
    target=logger,
)
_allowed_while_unavailable = BurstLogger(
    "Throttle %s ALLOWED requests unthrottled: Redis unavailable, and this "
    "scope fails open: %s (%s similar event(s) suppressed in the last %ss)",
    target=logger,
)


class ResilientThrottleMixin:
    """Decide, per throttle class, what a Redis outage means.

    Mix in ahead of a ``SimpleRateThrottle`` subclass. The key format
    moves under ``STRICT_NAMESPACE``, so ``CustomCache`` re-raises the
    connection error instead of reporting an empty history, and
    ``allow_request`` turns it into the class's policy — see the module
    docstring for which scopes refuse.

    An anonymous caller is the proven visitor (``get_ident``), never DRF's
    rightmost ``X-Forwarded-For`` hop: that is Traefik's peer, a Cloudflare
    edge node shared by everyone behind it (an internal ``10.42.x.x`` SNAT
    address before the Traefik Service moved to ``externalTrafficPolicy:
    Local``, proven in production 2026-09-16), so one caller could spend
    everyone's budget: at ``order_create_anon`` 10/minute, lock all guests
    out of checkout. ``client_ip_or_peer`` falls back to that peer only for
    a request whose provenance cannot be proven, because it is coarse but
    cannot be forged. An IPv6 visitor counts by its /64
    (``rate_limit_network``), the allocation one holder controls.
    """

    fail_closed: ClassVar[bool] = False
    cache_format = STRICT_NAMESPACE + "throttle_%(scope)s_%(ident)s"

    def get_ident(self, request) -> str:
        return rate_limit_network(client_ip_or_peer(request))

    def allow_request(self, request, view) -> bool:
        try:
            return self.take(request, view)
        except REDIS_UNAVAILABLE as exc:
            scope = getattr(self, "scope", None)
            if self.fail_closed:
                _denied_while_unavailable.report(scope, exc)
                raise
            _allowed_while_unavailable.report(scope, exc)
            return True

    def take(self, request, view) -> bool:
        """The budget check itself, which the outage policy above wraps:
        DRF's. A budget that must count requests arriving together
        overrides it (``giftcard.throttles.GiftCardCheckThrottle``)."""
        # A plain mixin, so it does not count as a throttle class of its own;
        # what follows it in every MRO is one.
        return cast(SimpleRateThrottle, super()).allow_request(request, view)


class UserOrIpRateThrottle(ResilientThrottleMixin, SimpleRateThrottle):
    """A scoped budget that applies to every caller, signed in or not.

    ``AnonRateThrottle.get_cache_key`` returns ``None`` for an
    authenticated request — that is its documented job, and it is the
    right base for the ``*AnonThrottle`` classes below, each of which
    has a ``UserRateThrottle`` sibling covering the other half.

    It is the wrong base for a budget that is meant to bound an
    *endpoint*. A scoped throttle built on it stops existing the moment
    the caller signs in, so "this endpoint must not be enumerable" and
    "a request amplifier against VIES" were true only of visitors. Five
    of these endpoints had no other throttle at all, which made logging
    in the way to remove the limit.

    Keyed by user id when authenticated and by the proven client IP
    otherwise (``ResilientThrottleMixin.get_ident``), so one signed-in
    caller cannot spend another's budget and a shared office IP no longer
    puts every colleague in one bucket.
    """

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            ident = f"user:{user.pk}"
        else:
            ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class VisitorRateThrottle(ResilientThrottleMixin, SimpleRateThrottle):
    """A scoped budget keyed on the proven visitor (``get_ident``) whether
    or not they are signed in.

    For an endpoint that needs no account: keyed on the account once
    signed in, as ``UserOrIpRateThrottle`` is, each new account would be a
    fresh budget for it.
    """

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


class UserBudgetThrottle(UserOrIpRateThrottle):
    """The day-scale ``user`` budget (``DEFAULT_THROTTLE_CLASSES``), the
    sibling of ``AnonIpRateThrottle``'s ``anon``. Fails open: browsing
    must survive a Redis blip."""

    scope = "user"


class AnonIpRateThrottle(ResilientThrottleMixin, AnonRateThrottle):
    """The anonymous half of an Anon/User pair, keyed on the visitor
    (``ResilientThrottleMixin.get_ident``); on its own, the day-scale
    ``anon`` budget (``DEFAULT_THROTTLE_CLASSES``), failing open.

    Anon-only by design: DRF's ``get_cache_key`` is ``None`` for an
    authenticated request, whose user-keyed sibling covers it.
    """


class UserIdRateThrottle(ResilientThrottleMixin, UserRateThrottle):
    """DRF's ``UserRateThrottle`` with this module's outage policy and
    proven-visitor identity (``ResilientThrottleMixin``)."""


class ViewCountThrottle(UserOrIpRateThrottle):
    """Tight per-caller throttle for the view-count increments — products
    and blog posts share one ``view_count`` budget per visitor."""

    scope = "view_count"


class StaffLoginThrottle(ResilientThrottleMixin, ScopedRateThrottle):
    """The platform staff token endpoint — a credential-guessing surface
    (``src/tenant/staff_api.py``). Scoped by the view's ``throttle_scope``,
    and keyed like every throttle here on the proven caller, so one
    caller behind a shared edge node cannot spend everyone's budget."""

    fail_closed = True
