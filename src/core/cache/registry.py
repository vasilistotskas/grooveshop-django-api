from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from django.utils.translation import gettext_lazy as _

# ``label`` and ``description`` accept lazy-translated strings via
# ``gettext_lazy``. ty does not narrow ``_StrPromise`` to ``str``, and
# adding a runtime ``str | _StrPromise`` annotation drags Django's
# private ``functional`` types into a public API. Use ``Any`` for these
# two fields to keep the signature ergonomic at call sites.
LazyStr = Any

#: The heading the cache page shows for each ``CacheSurface.group``.
GROUP_LABELS: dict[str, LazyStr] = {
    "catalog": _("Catalog"),
    "commerce": _("Commerce"),
    "content": _("Content"),
    "config": _("Configuration"),
    "general": _("General"),
}


@dataclass(frozen=True)
class DocumentQueue:
    """Storefront documents a surface purges by name, from a queue the
    surface's app keeps: ``claim`` takes what is pending, in batches the
    storefront accepts, and ``settle`` drops a batch once the storefront
    purged it, so a batch whose request failed is claimed again."""

    claim: Callable[[], list[list[str]]]
    settle: Callable[[list[str]], None]


@dataclass(frozen=True)
class CacheSurface:
    """A named slice of the cache that an admin can purge as a unit.

    A surface owns a set of key patterns across the two backend caches
    (Django's Redis and Nuxt's Nitro Redis) and may declare related
    surfaces that should be purged alongside it (e.g. invalidating
    ``pay_way`` should also invalidate the order serializer cache that
    embeds PayWay payloads).

    ``invalidates_gateway_feeds`` is a THIRD target, and not expressible
    as a key pattern: the catalog feeds are cached in the agent
    gateway's own Redis DB, which Django's cache backend cannot reach.
    The service calls the gateway's internal invalidate endpoint
    instead — see ``core.cache.gateway``.
    """

    code: str
    label: LazyStr
    description: LazyStr
    django_patterns: tuple[str, ...] = ()
    nuxt_patterns: tuple[str, ...] = ()
    invalidates_gateway_feeds: bool = False
    # A FOURTH target: the page-builder documents a changed record appears
    # on, queued by the builder app (``builder.cache_surfaces``). They are
    # sent to the storefront as ``builderDocuments``, which maps a
    # document to its own routes; no pattern describes them.
    builder_documents: DocumentQueue | None = None
    # Purging this surface follows a change to data the storefront reads
    # from /tenant/resolve (features, settings), so the storefront must
    # re-resolve the store and re-key its rendered pages. Sent to the
    # Nuxt purge endpoint as ``tenantConfig``.
    invalidates_tenant_config: bool = False
    related: tuple[str, ...] = ()
    icon: str = "database"
    group: str = "general"
    danger: bool = False
    # ``"app_label.ModelName"`` strings whose writes make this surface
    # stale. Declaring them makes the surface purge ITSELF on save and
    # delete — see ``core.cache.invalidation``. Without it a surface is
    # purge-on-demand only: an operator's edit stays invisible for the
    # full TTL, which is how a corrected PayWay description kept
    # serving the old English copy on a Greek storefront.
    #
    # Declare the merchant-edited models the surface renders. The purge is
    # batched per schema and runs off the request, so a catalogue import
    # costs one purge, not one per row.
    invalidated_by: tuple[str, ...] = ()
    # A save whose ``update_fields`` fall entirely inside this set does NOT
    # invalidate the surface. For bookkeeping writes that are frequent and
    # not what the cached pages are for: the stock decrement every order
    # makes (``src/order/inventory/stock.py``) would otherwise empty a store's
    # product cache on each sale. A full ``save()`` still invalidates, and so
    # does a save a model's app registers as significant
    # (``core.cache.invalidation.register_significant_save``): a product
    # that sells out or comes back.
    ignored_update_fields: frozenset[str] = frozenset()


_lock = threading.RLock()
_registry: dict[str, CacheSurface] = {}


def register_surface(surface: CacheSurface) -> CacheSurface:
    """Register a cache surface, replacing any existing entry with the same code."""

    with _lock:
        _registry[surface.code] = surface
    return surface


def get_surface(code: str) -> CacheSurface:
    with _lock:
        try:
            return _registry[code]
        except KeyError as exc:
            raise KeyError(
                _("Unknown cache surface: %(code)s") % {"code": code}
            ) from exc


def iter_surfaces() -> list[CacheSurface]:
    """Return surfaces sorted by group, then label, for stable UI order."""

    with _lock:
        items = list(_registry.values())
    items.sort(key=lambda s: (s.group, str(s.label)))
    return items


def expand_with_related(codes: Iterable[str]) -> list[str]:
    """Expand a list of surface codes by walking ``related`` references.

    Cycles are tolerated; each surface is visited once. Order preserves
    the user's selection so the audit log reads naturally.

    ``danger=True`` surfaces are NEVER included via the related cascade
    — they may only be purged when the operator explicitly selects
    them. This prevents an accidental wipe of a heavyweight cache
    (e.g. the whole response cache) when an admin clears a small surface
    that happens to reference it.
    """

    seen: set[str] = set()
    ordered: list[str] = []
    queue: list[str] = list(codes)
    is_top_level = True

    with _lock:
        while queue:
            batch = queue
            queue = []
            for code in batch:
                if code in seen or code not in _registry:
                    continue
                surface = _registry[code]
                if not is_top_level and surface.danger:
                    # Block heavy surfaces from auto-cascade; the
                    # operator must opt in by selecting them
                    # directly.
                    continue
                seen.add(code)
                ordered.append(code)
                queue.extend(surface.related)
            is_top_level = False

    return ordered


def _reset_for_tests() -> None:
    """Test-only helper — clear the registry. Not part of the public API."""

    with _lock:
        _registry.clear()
