"""The Nuxt purge patterns encode Nitro's Redis key layout.

Nitro stores each cache family under a different prefix, and a pattern
aimed at the wrong one silently matches nothing — the purge reports
success while the storefront keeps serving stale content. That is exactly
what the sitemap/RSS surface did before 2026-08-29, so these shapes are
pinned here against the layout observed in the live keyspace:

    cache:nitro:handlers:BlogCategoryDetail:websidegrblogcategory5_<hash>.json
    cache:nitro:functions:sitemap:blog-posts:webside.gr:...json
    cache:nitro:routes:_:index.<hash>:host.<hash>:xdeviceclass.<hash>.json
"""

from __future__ import annotations

import ast
import os
import re
from functools import lru_cache
from pathlib import Path

from django.apps import apps

from core.cache.invalidation import surfaces_invalidated_by
from core.cache.registry import get_surface, iter_surfaces
from core.cache.surfaces import (
    _escaped_pathname,
    nuxt_functions,
    nuxt_handlers,
    nuxt_handlers_matching,
    nuxt_page,
    nuxt_routes,
)


class TestPatternBuilders:
    def test_handler_patterns_target_the_handlers_prefix(self):
        assert nuxt_handlers("BlogPostViewSet") == (
            "cache:nitro:handlers:BlogPostViewSet*",
        )

    def test_function_patterns_target_the_functions_prefix(self):
        assert nuxt_functions("sitemap", "rss") == (
            "cache:nitro:functions:sitemap*",
            "cache:nitro:functions:rss*",
        )

    def test_fragment_patterns_lead_with_a_star(self):
        """Measured on production: ``Blog*`` -> 0 keys, ``*Blog*`` -> 270.

        ``getKeys()`` resolves its argument as a key PATH, so a bare
        prefix only matches whole ``:`` segments and a handler name is
        one whole segment (``BlogCategoryDetail``). Only a LEADING star
        reaches the purge endpoint's regex post-filter.
        """
        assert nuxt_handlers_matching("Blog") == (
            "cache:nitro:handlers:*Blog*",
        )

    def test_route_patterns_flatten_the_path_like_nitro_does(self):
        """Nitro strips non-word chars and truncates the path to 16."""
        assert nuxt_routes("/blog") == ("cache:nitro:routes:_:*blog*",)
        assert nuxt_routes("/products") == ("cache:nitro:routes:_:*products*",)

    def test_route_pattern_matches_every_page_in_the_family(self):
        """One pattern clears a whole family; the endpoint globs it."""
        (pattern,) = nuxt_routes("/blog")
        # Mirror the purge endpoint's mid-glob handling.
        regex = re.compile(
            "^"
            + ".*".join(re.escape(part) for part in pattern.split("*"))
            + "$"
        )

        # Keys Nitro would write for the SWR-cached blog pages.
        for key in (
            "cache:nitro:routes:_:blog.abc123:host.def.json",
            "cache:nitro:routes:_:blogcategories.a:host.b.json",
            "cache:nitro:routes:_:blogcategory5PC.a:host.b.json",
            "cache:nitro:routes:_:blogpost42mnhmhr.a:host.b.json",
        ):
            assert regex.match(key), key

        assert not regex.match("cache:nitro:routes:_:index.a:host.b.json")


def _purged(patterns, key: str) -> bool:
    """Whether the purge endpoint takes ``key`` for one of ``patterns``
    (``patternToMatcher``, ``server/api/admin/cache/purge.post.ts``)."""
    return any(
        re.match(
            "^" + ".*".join(re.escape(part) for part in p.split("*")) + "$", key
        )
        for p in patterns
    )


#: Keys Nitro writes for the blog's pages, by the page they are.
BLOG_KEYS = {
    "list": "blog.h1:host.h2:xdeviceclass.h3.json",
    "list in English": "enblog.h1:host.h2:xdeviceclass.h3.json",
    "list, payload": "blog_payloadjson.h1:host.h2:xdeviceclass.h3.json",
    "list in English, payload": "enblog_payloadjs.h1:host.h2.json",
    "category": "blogcategory5kin.h1:host.h2.json",
    "categories": "blogcategories.h1:host.h2.json",
    "author": "blogauthor1.h1:host.h2.json",
    "post 34": "blogpost34ti.h1:host.h2.json",
    "post 34 in English": "enblogpost34ti.h1:host.h2.json",
    "post 77": "blogpost77ti.h1:host.h2.json",
}


class TestAPostThatChanged:
    def _taken(self, patterns) -> set[str]:
        return {
            name
            for name, key in BLOG_KEYS.items()
            if _purged(patterns, f"cache:nitro:routes:_:{key}")
        }

    def test_its_surface_takes_every_list_and_no_post(self):
        assert self._taken(get_surface("blog_posts").nuxt_patterns) == {
            "list",
            "list in English",
            "list, payload",
            "list in English, payload",
            "category",
            "categories",
            "author",
        }

    def test_a_posts_address_takes_it_in_every_language(self):
        assert self._taken(nuxt_routes("/blog/post/34")) == {
            "post 34",
            "post 34 in English",
        }

    def test_one_page_is_not_the_pages_under_it(self):
        assert self._taken(nuxt_page("/blog")) == {
            "list",
            "list in English",
            "list, payload",
            "list in English, payload",
        }


class TestSurfacesPurgeRenderedPages:
    """A merchant edit must drop the HTML, not just the JSON behind it."""

    def test_blog_surface_purges_blog_pages(self):
        patterns = get_surface("blog").nuxt_patterns
        assert "cache:nitro:routes:_:*blog*" in patterns
        # Regression: the bare-prefix form matched zero keys.
        assert "cache:nitro:handlers:*Blog*" in patterns
        assert "cache:nitro:handlers:Blog*" not in patterns

    def test_product_surfaces_purge_catalogue_pages(self):
        for code in ("products", "categories"):
            assert (
                "cache:nitro:routes:_:*products*"
                in get_surface(code).nuxt_patterns
            ), code

    def test_sitemap_surface_targets_cached_functions(self):
        patterns = get_surface("sitemap_seo").nuxt_patterns
        assert "cache:nitro:functions:sitemap*" in patterns
        assert "cache:nitro:functions:rss*" in patterns
        # Regression: these used to be `cache:nitro:routes:__sitemap__*`
        # and `:rss*`, which match no key Nitro ever writes.
        assert not any(p.startswith("cache:nitro:routes:__") for p in patterns)

    def test_sitemap_surface_purges_the_cached_sitemap(self):
        """The storefront caches /sitemap.xml as a route, per host, under
        Nitro's escaped pathname ``sitemapxml``; the module's own cache
        sat in pod memory, out of every purge's reach."""
        assert (
            "cache:nitro:routes:_:*sitemapxml*"
            in get_surface("sitemap_seo").nuxt_patterns
        )

    def test_news_sitemap_route_is_declared_on_the_seo_surface(self):
        assert (
            "cache:nitro:routes:_:*newssitemapxml*"
            in get_surface("sitemap_seo").nuxt_patterns
        )

    def test_store_pages_surface_purges_the_settings_read_and_every_page(
        self,
    ):
        """A feature switch shows on every page (navigation, footer), so
        this surface clears the whole route family; the purge endpoint
        keeps only the purging store's keys."""
        assert get_surface("store_pages").nuxt_patterns == (
            "cache:nitro:handlers:settingsPublic*",
            # Trailing star on a whole segment: the endpoint lists the
            # family by prefix (``getKeys``), with no regex filter.
            "cache:nitro:routes:_:*",
        )


class TestSiteRootPathname:
    """Nitro stores "/" under the literal segment ``index``.

    Verified in the live staging keyspace:
    ``cache:nitro:routes:_:index.il7asoJjJE:host.<hash>:xdeviceclass.<hash>.json``

    Before this was handled, ``nuxt_routes("/")`` stripped every
    non-word character to an empty string and produced
    ``cache:nitro:routes:_:**`` — matching EVERY cached page render, so
    a caller wanting to drop just the homepage dropped the whole site's
    SSR cache. Measured on staging: the broad form matched 9 route keys,
    the ``index`` form matches 1.
    """

    def test_root_maps_to_the_index_segment(self):
        assert _escaped_pathname("/") == "index"
        assert _escaped_pathname("") == "index"

    def test_root_pattern_is_not_a_catch_all(self):
        (pattern,) = nuxt_routes("/")

        assert pattern == "cache:nitro:routes:_:*index*"
        assert pattern != "cache:nitro:routes:_:**"

    def test_ordinary_paths_are_unchanged(self):
        assert _escaped_pathname("/about") == "about"
        assert _escaped_pathname("/products/category") == "productscategory"

    def test_pathname_is_truncated_to_sixteen_chars(self):
        assert _escaped_pathname("/a-very-long-path-that-keeps-going") == (
            "averylongpaththa"
        )


class TestPageConfigSurface:
    """The content pages: a content page edit must not sit behind
    Nitro's SSR cache for the rest of its TTL."""

    def test_names_the_real_nuxt_content_page_handlers(self):
        """The Nuxt handler names here are ``defineCachedEventHandler``
        ``name:`` values from the storefront repo; there is no
        cross-repo check, so a wrong one silently matches nothing. That
        happened: an operator's menu edit stayed invisible on staging
        because the purge named a handler that does not exist. Pinned
        because the correct names are not guessable from this side.
        """
        patterns = get_surface("page_config").nuxt_patterns

        assert "cache:nitro:handlers:ContentPageViewSet*" in patterns
        assert "cache:nitro:handlers:ContentPageDetailViewSet*" in patterns

    def test_purges_both_the_json_and_the_rendered_html(self):
        patterns = get_surface("page_config").nuxt_patterns

        # The JSON the pages are built from...
        assert "cache:nitro:handlers:ContentPageDetailViewSet*" in patterns
        # ...and the HTML already built from it. Purging only the first
        # leaves the storefront serving the old page.
        assert "cache:nitro:routes:_:*" in patterns

    def test_purges_every_cached_page_of_the_store(self):
        """Every page links content pages (the footers, the checkout's
        legal strip), and a custom content page's path is the
        merchant's own. A fixed list of routes left those pages stale
        for up to 600 s. The purge endpoint keeps only the purging
        store's keys (``host``)."""
        endpoint = _endpoint_regex
        patterns = get_surface("page_config").nuxt_patterns

        for key in (
            "cache:nitro:routes:_:index.a1:host.b2.json",
            "cache:nitro:routes:_:enproducts.a1:host.b2.json",
            "cache:nitro:routes:_:mycustomlandingpa.a1:host.b2.json",
            "cache:nitro:routes:_:blogpost42mnhmhr.a1:host.b2.json",
        ):
            assert any(endpoint(p).match(key) for p in patterns), key
        # Pages only, not another cache family.
        assert not any(
            endpoint(p).match("cache:nitro:functions:sitemap:x")
            for p in patterns
            if p.startswith("cache:nitro:routes:")
        )

    def test_declares_no_django_patterns(self):
        """Nothing in page_config is ``@cache_methods``-decorated, not
        even ContentPageViewSet.
        A pattern here would match zero keys and report success, which
        is the failure mode this whole module guards against.
        """
        assert get_surface("page_config").django_patterns == ()


class TestPromotionsSurface:
    def test_purges_the_offers_handler_and_page(self):
        patterns = get_surface("promotions").nuxt_patterns

        assert "cache:nitro:handlers:PublicPromotionList*" in patterns
        assert "cache:nitro:routes:_:*offers*" in patterns


def _project_python_files(root):
    """Yield the repo's ``.py`` files: the root's own, then every package.

    Descends only into directories holding an ``__init__.py`` — every
    Django app is one — rather than walking everything and skipping a
    list of known non-source trees. That list kept falling behind: the
    local ``mediafiles/`` held millions of uploaded files, and the walk
    through it outran this test's 600 s timeout under a full parallel
    run, which pytest-timeout ends by killing the worker ("node down:
    Not properly terminated").
    """
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d
            for d in dirnames
            if os.path.isfile(os.path.join(dirpath, d, "__init__.py"))
        ]
        for filename in filenames:
            if filename.endswith(".py"):
                yield Path(dirpath) / filename


class TestNoDeadDjangoPatterns:
    """Registry-wide invariant: a viewset-shaped pattern must name a
    class that actually carries ``@cache_methods``.

    ``cache_methods`` builds each key prefix as ``{ClassName}_{method}``,
    so ``*SomeViewSet_*`` only matches if SomeViewSet is decorated. A
    pattern naming an undecorated class matches ZERO keys and the purge
    reports success while the storefront keeps serving stale content.

    Two live instances of exactly that were found and removed on
    2026-09-01: ``*SettingsViewSet_*`` on the settings surface (no such
    class exists — the settings API is two plain @api_view functions)
    and ``*ContentPageViewSet_*`` on a newly added page_config surface
    (the class exists but carries no decorator).

    This test is the general guard, so the next one cannot be added by
    hand without being caught.
    """

    @staticmethod
    @lru_cache(maxsize=1)
    def _decorated_class_names() -> frozenset[str]:
        """Every class carrying ``@cache_methods``, read from source.

        Cached: the scan walks the whole repo, and running it once per
        test doubled this module's runtime.

        AST rather than import-and-introspect: the decorator wraps
        methods in place and leaves no marker on the class, so there is
        nothing to detect at runtime.
        """
        root = Path(__file__).resolve().parents[4]
        names: set[str] = set()
        # ``src`` is not a package, so the walk from the root stops
        # at it: the apps are walked from there.
        for path in (
            *_project_python_files(root),
            *_project_python_files(root / "src"),
        ):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError, UnicodeDecodeError:
                continue
            if "@cache_methods" not in text:
                continue
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                for dec in node.decorator_list:
                    func = dec.func if isinstance(dec, ast.Call) else dec
                    if (
                        isinstance(func, ast.Name)
                        and func.id == "cache_methods"
                    ):
                        names.add(node.name)
        return frozenset(names)

    def test_every_viewset_pattern_names_a_decorated_class(self):
        decorated = self._decorated_class_names()
        # Sanity: the scan itself must work, or this test passes
        # vacuously for the worst possible reason.
        assert "BlogPostViewSet" in decorated, decorated
        assert "ProductCategoryViewSet" in decorated

        dead = []
        for surface in iter_surfaces():
            for pattern in surface.django_patterns:
                match = re.fullmatch(
                    r"\*([A-Za-z0-9]+View(?:Set)?)_\*", pattern
                )
                if match and match.group(1) not in decorated:
                    dead.append((surface.code, pattern))

        assert not dead, (
            f"These patterns match no cache key because the class is not "
            f"@cache_methods-decorated: {dead}"
        )

    def test_every_decorated_class_is_purgeable(self):
        """The reverse gap: a cached viewset no surface can invalidate
        keeps serving stale data for the full DEFAULT_CACHE_TTL with no
        operator recourse.
        """
        covered = set()
        for surface in iter_surfaces():
            for pattern in surface.django_patterns:
                match = re.fullmatch(
                    r"\*([A-Za-z0-9]+View(?:Set)?)_\*", pattern
                )
                if match:
                    covered.add(match.group(1))

        uncovered = sorted(self._decorated_class_names() - covered)

        assert not uncovered, (
            f"@cache_methods-decorated but no surface purges them: {uncovered}"
        )


def _endpoint_regex(pattern: str):
    """The purge endpoint's mid-glob matcher (``purge.post.ts``)."""
    return re.compile(
        "^" + ".*".join(re.escape(part) for part in pattern.split("*")) + "$"
    )


class TestPrefixedLocalePages:
    """The storefront caches every page under each prefixed locale too
    (``/en``, ``/en/products/...``); a purge must reach them."""

    EN_HOME = "cache:nitro:routes:_:en.a1:host.b2:xdeviceclass.c3.json"

    def _matches(self, code: str, key: str) -> bool:
        return any(
            _endpoint_regex(p).match(key)
            for p in get_surface(code).nuxt_patterns
        )

    def test_page_config_purges_each_locale_home(self):
        assert self._matches("page_config", self.EN_HOME)
        assert self._matches(
            "page_config", "cache:nitro:routes:_:index.a:host.b.json"
        )

    def test_family_patterns_reach_prefixed_pages(self):
        assert self._matches(
            "products", "cache:nitro:routes:_:enproducts3some.a:host.b.json"
        )
        assert self._matches(
            "blog", "cache:nitro:routes:_:enblogpost42mnh.a:host.b.json"
        )


def _purge_endpoint_matches(pattern: str, key: str) -> bool:
    """Does the purge endpoint (``purge.post.ts``) claim ``key``?

    ``patternToMatcher`` strips the ``cache:`` mount, takes what precedes
    the first ``*`` as the prefix and, for a star anywhere but the end,
    keeps a regex post-filter. The endpoint lists the keys under
    unstorage's ``normalizeBaseKey(prefix)``, which ends the prefix with
    ``:``, so a trailing star only matches on a whole segment boundary.
    ``key`` is relative to the ``cache`` mount, as ``getKeys()`` returns it.
    """
    stripped = pattern.removeprefix("cache:")
    star = stripped.find("*")
    if star == -1:
        return key.startswith(stripped.strip(":") + ":")
    base = stripped[:star].strip(":")
    if base and not key.startswith(base + ":"):
        return False
    if star == len(stripped) - 1:
        return True
    return bool(_endpoint_regex(stripped).match(key))


class TestLoyaltySurface:
    """The storefront's one cached loyalty read, by the kind it caches it as.

    ``loyalty-tiers`` is a ``defineCachedRoute`` (stored under
    ``nitro:handlers:``) and the one public loyalty endpoint
    (``LoyaltyViewSet.get_permissions``); a signed-in shopper's summary is
    never cached, so there is nothing else to purge.
    """

    def _purges(self, key: str) -> bool:
        return any(
            _purge_endpoint_matches(pattern, key)
            for pattern in get_surface("loyalty").nuxt_patterns
        )

    def test_purges_exactly_the_tier_ladder_and_every_page(self):
        assert get_surface("loyalty").nuxt_patterns == (
            "cache:nitro:handlers:loyalty-tiers*",
            "cache:nitro:routes:_:*",
        )

    def test_purges_any_page_a_loyalty_section_can_sit_on(self):
        """The ``loyalty_hero`` section is placed by the page builder on
        any page, so the home page and a merchant's own page go with the
        programme page."""
        for key in (
            "nitro:routes:_:index.a1:host.b2:xdeviceclass.c3.json",
            "nitro:routes:_:loyaltyprogram.a1:host.b2:xdeviceclass.c3.json",
            "nitro:routes:_:mycustomlandingpa.a1:host.b2:xdeviceclass.c3.json",
        ):
            assert self._purges(key), key

    def test_purges_the_tier_ladder_in_the_shape_nitro_stores_it(self):
        # A handler key is ``tenantCacheKey`` (host, locale, key, epoch and a
        # hash) through ``escapeKey``: every non-word character removed
        # but ``_`` (``server/utils/cacheKey.ts``).
        key = "nitro:handlers:loyalty-tiers:shopexamplegr__el__loyaltytiers__e3_1abc2def.json"

        assert self._purges(key)


class TestNoPurgeNamesThatMatchNothing:
    """Handler names the storefront no longer declares.

    Each was a cached handler in the storefront's ``server/`` and was
    deleted there (``git log -S<name> -- server/``); a purge of it
    reports success and clears nothing.
    """

    REMOVED = {
        # Product image list and detail proxies: deleted in the 2026-08
        # dead-code sweep; ``ProductImagesViewSet`` (plural,
        # ``/products/[id]/images``) is the one that remains.
        "ProductImageViewSet",
        "ProductImageDetail",
        # Product tag list: deleted in the same sweep.
        "ProductTagsViewSet",
        # The programme's figures are read from the one public settings
        # payload (``settingsPublic``).
        "loyalty-settings",
        # The ACS station list proxy was deleted in the 2026-08 sweep and
        # the nearest-station proxy with the pickup-point search.
        "shipping.acs.stations",
        "shipping.acs.nearest",
        # The anonymous loyalty summary: ``/loyalty/summary`` answers 401 to
        # an anonymous caller (``IsAuthenticated``), a cached function
        # rethrows that without storing it, so no entry ever existed.
        "LoyaltySummaryAnon",
    }

    def test_no_surface_purges_a_removed_name(self):
        purged = {
            (surface.code, name)
            for surface in iter_surfaces()
            for pattern in surface.nuxt_patterns
            for name in self.REMOVED
            if pattern
            in (
                *nuxt_handlers(name),
                *nuxt_functions(name),
                *nuxt_handlers_matching(name),
            )
        }

        assert purged == set()


class TestProductsSurfaceBrandAndVariantReads:
    """Two cached storefront handlers hold data the ``products`` surface is
    already marked stale by, and no surface purged them: the brand list
    (``server/api/products/brands/all.get.ts``) and a product's variants
    (``server/api/products/[id]/variants.get.ts``), each a
    ``defineCachedRoute``, so stored under ``nitro:handlers:``."""

    def test_purges_the_brand_list_and_the_variants_as_handlers(self):
        patterns = get_surface("products").nuxt_patterns

        assert {
            pattern
            for pattern in patterns
            if "ProductBrandAll" in pattern
            or "ProductVariantsViewSet" in pattern
        } == {
            "cache:nitro:handlers:ProductBrandAll*",
            "cache:nitro:handlers:ProductVariantsViewSet*",
        }

    def test_the_patterns_match_the_keys_nitro_stores(self):
        # ``tenantCacheKey`` of the handlers' ``getKey`` (``product-brands-all``
        # and ``product-variants:<id>``) through ``escapeKey``.
        patterns = get_surface("products").nuxt_patterns
        for key in (
            "nitro:handlers:ProductBrandAll:shopexamplegr__el__productbrandsall__e3_1abc2def.json",
            "nitro:handlers:ProductVariantsViewSet:shopexamplegr__el__productvariants42__e3_1abc2def.json",
        ):
            assert any(
                _purge_endpoint_matches(pattern, key) for pattern in patterns
            ), key

    def test_a_brand_or_variant_edit_purges_what_the_storefront_caches_of_it(
        self,
    ):
        """The surface a model marks stale is the one that purges the
        handler reading it."""
        for label, handler in (
            ("product.Brand", "ProductBrandAll"),
            ("product.ProductVariantGroup", "ProductVariantsViewSet"),
            (
                "product.ProductVariantGroupTranslation",
                "ProductVariantsViewSet",
            ),
        ):
            codes = surfaces_invalidated_by(apps.get_model(label))
            assert codes == ["products"], label
            assert (
                f"cache:nitro:handlers:{handler}*"
                in get_surface(codes[0]).nuxt_patterns
            ), label
