"""
Utility view helpers.

cache_methods
-------------
A class decorator that applies Django's ``cache_page`` to named methods.
``cache_page`` alone is not safe for authenticated APIs because it caches
by URL only: two users with different auth tokens hitting the same URL get
each other's responses.  ``vary_on_headers("Authorization", "Cookie")`` is
chained so Django includes those headers in the cache key, ensuring per-user
(and per-session) segregation.

The ORDER of that chaining is load-bearing and was wrong: ``cache_page``
must be the OUTER decorator. See the comment beside it — with the two
swapped, ``Cookie`` never entered the key and a session-authenticated
staff response was served to the next anonymous caller for the whole
TTL.

``timeout`` is how long an entry is kept, whatever the response says:
``cache_page`` passes it to ``CacheMiddleware`` as ``page_timeout``,
which takes precedence over the response's ``Cache-Control: max-age``.
An answer that stops holding at a moment it computes itself (a delivery
date that moves at the dispatch cutoff) passes ``timeout=None`` and sets
its own ``max-age``: the middleware then keeps the entry for exactly
that long. Such a method must set it on every response it returns
(:func:`requires_max_age`).

In test mode or when ``settings.DISABLE_CACHE`` is True the decorator is
a no-op so tests are never affected by cache residue.
"""

import sys
from functools import wraps

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import QueryDict
from django.utils.cache import get_max_age
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_headers
from rest_framework.request import Request


class TranslationsProcessingMixin:
    EXPECTED_TRANSLATION_KEY_PARTS = 3

    @staticmethod
    def process_translations_data(request: Request):
        if request.content_type.startswith("multipart/form-data") and any(
            key.startswith("translations.") for key in request.data
        ):
            data = QueryDict(mutable=True)
            data.update(request.data)

            translations = {}
            for key, value in data.items():
                if key.startswith("translations."):
                    parts = key.split(".")
                    if (
                        len(parts)
                        == TranslationsProcessingMixin.EXPECTED_TRANSLATION_KEY_PARTS
                    ):
                        lang_field, field_name = parts[1], parts[2]
                        translations.setdefault(lang_field, {})[field_name] = (
                            value
                        )

            for key in list(data.keys()):
                if key.startswith("translations."):
                    data.pop(key)

            data["translations"] = translations

            request._full_data = data

        return request


cache_methods_registry = []


def response_cache_key_prefix(class_name: str, method_name: str) -> str:
    """The ``cache_page`` key prefix for one ViewSet method.

    Leads with the running release: a deploy that changes what an
    endpoint returns would otherwise keep serving the previous
    release's cached body until it expired (seen 2026-09-24: a blog
    list cached before the SEO move still lacked its SEO fields).
    The old release's entries are never read again and expire on
    their own TTL. Only the response cache is scoped this way —
    sessions, throttle counters and locks share the cache and must
    survive a deploy. The purge patterns (``*<Class>ViewSet_*`` in
    each app's ``cache_surfaces.py``) match inside the key, so they reach
    every release's entries.
    """
    return f"{settings.RELEASE_VERSION}.{class_name}_{method_name}"


def requires_max_age(func):
    """Refuse a response that does not say how long it may be cached.

    For a method cached with ``timeout=None``: without a page timeout,
    ``UpdateCacheMiddleware`` keeps the entry for the response's
    ``max-age``, and for ``CACHE_MIDDLEWARE_SECONDS`` when it has none,
    a lifetime nobody chose for that answer.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        response = func(*args, **kwargs)
        if get_max_age(response) is None:
            raise ImproperlyConfigured(
                f"{func.__qualname__} is cached for the max-age it "
                "states (cache_methods(None, ...)) and returned a "
                "response without one: set Cache-Control max-age on it."
            )
        return response

    return wrapper


def cache_methods(timeout, methods, *, cache=None):
    def class_decorator(cls):
        if cls not in cache_methods_registry:
            cache_methods_registry.append(cls)

        skip_caching = (
            "test" in sys.argv
            or "pytest" in sys.argv[0]
            or any("pytest" in arg for arg in sys.argv)
            or getattr(settings, "DISABLE_CACHE", False)
        )

        if skip_caching:
            return cls

        for method_name in methods:
            func = getattr(cls, method_name)
            class_name = cls.__name__
            key_prefix = response_cache_key_prefix(class_name, method_name)
            cache_decorator = cache_page(
                timeout, cache=cache, key_prefix=key_prefix
            )
            vary_decorator = vary_on_headers("Authorization", "Cookie")
            # ``cache_page`` OUTSIDE, ``vary_on_headers`` INSIDE.
            #
            # The comment that stood here claimed the opposite — that
            # "vary_on_headers must wrap cache_page so the Vary header
            # is set before the cache layer reads it" — and the code
            # followed it. It is backwards: an outer decorator's
            # post-processing runs AFTER the inner one's, and
            # ``UpdateCacheMiddleware.process_response`` calls
            # ``learn_cache_key`` (which reads the response's ``Vary``)
            # from inside ``cache_page``. So the key was learned with an
            # EMPTY header list and ``Cookie`` never entered it.
            #
            # Measured, populating the cache as one caller and reading
            # it as another:
            #
            #   vary OUTSIDE (before): keys differ by cookie : False
            #                          anon HITS staff entry : True
            #   vary INSIDE  (after):  keys differ by cookie : True
            #                          anon HITS staff entry : False
            #
            # ``Authorization`` was accidentally safe: Django patches
            # that one itself in ``learn_cache_key``. Session auth was
            # not, and ``SessionAuthentication`` is in
            # ``DEFAULT_AUTHENTICATION_CLASSES``.
            # With no fixed timeout the response's own ``max-age`` is the
            # entry's lifetime, so a response must carry one.
            func = requires_max_age(func) if timeout is None else func
            decorated_func = method_decorator(cache_decorator)(
                method_decorator(vary_decorator)(func)
            )
            # ``method_decorator`` copies ``func.__dict__`` shallowly, so
            # the wrapper would hold the SAME ``kwargs`` dict as ``func``
            # — for an inherited method, the base class's. drf-spectacular
            # keeps a method's ``@extend_schema`` in ``kwargs["schema"]``,
            # and skips its own isolation for a method defined on the
            # class (which this wrapper is), so every cached viewset wrote
            # into one dict and the last one decorated documented all of
            # them: ``GET /api/v1/country`` was served as PayWay rows.
            # The same copy drf-spectacular's ``isolate_view_method`` makes.
            if hasattr(func, "kwargs"):
                decorated_func.kwargs = dict(func.kwargs)
            setattr(cls, method_name, decorated_func)
        return cls

    return class_decorator
