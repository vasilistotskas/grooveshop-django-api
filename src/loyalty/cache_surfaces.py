"""The loyalty app's cache surfaces, which
``core.cache.surfaces.register_default_surfaces`` registers at boot."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _

from core.cache.registry import CacheSurface
from core.cache.surfaces import NUXT_ROUTE_PREFIX, nuxt_handlers

SURFACES = (
    CacheSurface(
        code="loyalty",
        label=_("Loyalty"),
        description=_(
            "Loyalty settings, tiers, and summaries surfaced on"
            " the storefront. Backend Loyalty ViewSets are not"
            " ``@cache_methods``-decorated so this purge only hits"
            " the Nuxt SSR cache."
        ),
        # Django side: Loyalty ViewSets are not ``cache_methods``-
        # decorated. Pattern intentionally omitted.
        django_patterns=(),
        # The tier ladder is the only cached loyalty read the storefront
        # shares between visitors: ``/loyalty/tiers`` is the one public
        # loyalty endpoint (``LoyaltyViewSet.get_permissions``), and a
        # signed-in shopper's summary is never cached. The programme's
        # figures are read from the one public settings payload, which the
        # ``settings`` surface purges.
        nuxt_patterns=nuxt_handlers("loyalty-tiers")
        # Every cached page of the store, as ``page_config`` does: the
        # ``loyalty_hero`` section reads the ladder and the page builder
        # puts it on any page (``/loyalty-program``, the home page, a
        # merchant's own page), and no list of routes knows which. The
        # storefront's route rules would otherwise serve the old ladder
        # for 300 s (``/``) to 600 s (``/loyalty-program``, custom pages).
        # The purge endpoint narrows the pattern to this store's keys.
        + (f"{NUXT_ROUTE_PREFIX}_:*",),
        # What that read shows: the ladder, and its names, which parler
        # keeps in their own rows.
        # ``LoyaltyPause`` is not listed: it only bounds when points expire,
        # which no cached read shows.
        invalidated_by=(
            "loyalty.LoyaltyTier",
            "loyalty.LoyaltyTierTranslation",
        ),
        icon="loyalty",
        group="commerce",
    ),
)
