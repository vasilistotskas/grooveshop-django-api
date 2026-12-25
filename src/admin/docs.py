"""Documentation-site URL builder for admin help and What's New guide links."""

from __future__ import annotations

from django.conf import settings
from django.utils import translation


def active_language_code() -> str:
    """Reader's active admin language code (e.g. ``"el"`` or ``"en"``)."""
    language = translation.get_language()
    assert language is not None  # an admin page renders in a language
    return language.split("-")[0]


def admin_guide_url(path: str, lang_code: str) -> str:
    """Build a docs-site URL for an admin-guide *path* in *lang_code*.

    *path* is the English-form admin-guide path (e.g. ``"/admin/"`` or
    ``"/admin/sales/orders"``). Greek lives under ``/el/admin/...``; every
    other language uses the unprefixed English path. Returns ``""`` when
    ``settings.DOCS_URL`` or *path* is empty.
    """
    docs_base = settings.DOCS_URL.rstrip("/")
    if not docs_base or not path:
        return ""
    prefix = "/el" if lang_code == "el" else ""
    guide_path = path if path.startswith("/") else f"/{path}"
    return f"{docs_base}{prefix}{guide_path}"
