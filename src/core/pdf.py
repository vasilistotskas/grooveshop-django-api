"""Render HTML to PDF via WeasyPrint without changing Pillow's global state.

Importing ``weasyprint`` imports ``weasyprint.images``, which sets
``PIL.ImageFile.LOAD_TRUNCATED_IMAGES = True`` for the whole process. Once a
worker has made a PDF, Pillow would silently accept cut-off uploads and
imported pictures as whole. Every WeasyPrint call in the repository goes
through :func:`render_html_pdf`, which restores that flag after the lazy
import resolves.
"""

from __future__ import annotations

from PIL import ImageFile
lazy from weasyprint import HTML
lazy from weasyprint.urls import URLFetcher


def render_html_pdf(html: str, *, allow_fetches: bool = False) -> bytes:
    """Render *html* to PDF bytes via WeasyPrint.

    By default, WeasyPrint's URL fetcher allows no protocols so merchant
    HTML cannot make the worker fetch arbitrary addresses.
    """
    html_class = HTML
    url_fetcher = None if allow_fetches else URLFetcher(allowed_protocols=())
    # weasyprint.images turns this on at import time for the whole process.
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    document = (
        html_class(string=html)
        if url_fetcher is None
        else html_class(string=html, url_fetcher=url_fetcher)
    )
    return document.write_pdf()
