"""Which locale a builder read is answered in.

A builder document is OPERATOR CONTENT held in JSON with a per-language
overlay, not parler translations, so the usual "ship every translation,
let the client pick" route is not open to it: the structure is one, and
only the overlay varies by language.

It is resolved server-side from an explicit ``?locale=`` against the
bound store's ``served_locales`` and ``default_locale``. The storefront
proxies these endpoints and already knows the locale it is rendering
(``event.context.locale``), which it passes both as this parameter and
as ``X-Language`` — the header the request is answered in
(``core.middleware.locale.RequestLanguageMiddleware``). The explicit
parameter selects the operator content and keeps the caches honest:
both sides key on the value they passed.
"""

from __future__ import annotations

from tenant.membership import bound_tenant

LOCALE_PARAM = "locale"


def _store():
    store = bound_tenant()
    if store is None:
        raise RuntimeError(
            "Builder locale resolution requires a bound store tenant."
        )
    return store


def resolve_locale(candidate: str | None) -> str:
    """The language code *candidate* names when the bound store serves it;
    anything missing, blank, unknown, or not in the store's
    ``served_locales`` falls back to the store's ``default_locale`` rather
    than failing: these reads mean "serve the store's own language", not
    "the request is broken"."""
    store = _store()
    code = (candidate or "").strip().lower()
    return code if code in store.served_locales else store.default_locale


def requested_locale(request) -> str:
    """The served language code ``request`` asked for (``?locale=``), or the
    bound store's ``default_locale`` when ``request`` is ``None`` or the
    parameter is missing, blank, unknown, or not served."""
    return resolve_locale(
        None if request is None else request.query_params.get(LOCALE_PARAM)
    )
