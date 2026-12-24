"""The redirects app's cache surfaces, which
``core.cache.surfaces.register_default_surfaces`` registers at boot."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _

from core.cache.registry import CacheSurface
from core.cache.surfaces import nuxt_functions

SURFACES = (
    CacheSurface(
        code="redirects",
        label=_("Redirects"),
        description=_(
            "The list of the store's redirects that the storefront keeps."
            " Purges itself when a redirect is saved or deleted."
        ),
        # The public read (``redirects.views``) is keyed by the store's cache
        # generation, which the save bumps. The storefront's copy is the
        # ``defineCachedFunction`` named ``redirectMap``.
        django_patterns=(),
        nuxt_patterns=nuxt_functions("redirectMap"),
        invalidated_by=("redirects.Redirect",),
        icon="alt_route",
        group="content",
    ),
)
