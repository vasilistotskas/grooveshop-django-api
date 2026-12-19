"""The loyalty app's cache surfaces, which
``core.cache.surfaces.register_default_surfaces`` registers at boot."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _

from core.cache.registry import CacheSurface
from core.cache.surfaces import nuxt_functions, nuxt_handlers, nuxt_routes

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
        # The tier ladder is a cached handler; the anonymous summary is a
        # cached FUNCTION (``defineCachedFunction``, keyed per store and
        # language), so ``nuxt_handlers`` never reached it. The programme's
        # figures are read from the one public settings payload, which the
        # ``settings`` surface purges.
        nuxt_patterns=nuxt_handlers("loyalty-tiers")
        + nuxt_functions("LoyaltySummaryAnon")
        # The cached programme page renders them.
        + nuxt_routes("/loyalty-program"),
        # What those reads show: the ladder, and its names, which parler
        # keeps in their own rows (the summary's next tier reads them too).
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
