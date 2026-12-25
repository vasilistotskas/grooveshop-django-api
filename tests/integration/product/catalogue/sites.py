"""Pictures at the addresses of a file: a stand-in for ``safe_fetch``, which
has tests of its own (``tests/unit/core/net/test_safe_fetch.py``)."""

from __future__ import annotations

import io
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from django.core.files.base import ContentFile
from PIL import Image

from core.net.safe_fetch import FetchedResponse, FetchStatusError
from product.models import Product, ProductImage
from tests.integration.product.catalogue.uploads import csv_file


def picture(color: str = "red", size: int = 40, kind: str = "PNG") -> bytes:
    content = io.BytesIO()
    Image.new("RGB", (size, size), color).save(content, kind)
    return content.getvalue()


A, B, C = (f"https://img.example.com/{name}.png" for name in "abc")


class Sites:
    """What is at each address; anything else answers 404."""

    def __init__(self) -> None:
        self.there: dict[str, bytes | Exception | Callable[[], Any]] = {}
        #: Every address asked for, in order.
        self.asked: list[str] = []
        #: The most that were open at once, of one site and of all.
        self.most_of_site = 0
        self.most = 0
        self._open: Counter[str] = Counter()
        self._lock = threading.Lock()
        self.seconds = 0.0

    def __call__(self, url: str, *, max_bytes: int) -> FetchedResponse:
        site = str(urlsplit(url).hostname)
        with self._lock:
            self.asked.append(url)
            self._open[site] += 1
            self.most_of_site = max(self.most_of_site, self._open[site])
            self.most = max(self.most, self._open.total())
        try:
            time.sleep(self.seconds)
            found = self.there.get(url, FetchStatusError(404, url))
            if callable(found):
                found = found()
            if isinstance(found, Exception):
                raise found
            return FetchedResponse(url, found, "text/plain")
        finally:
            with self._lock:
                self._open[site] -= 1


def image(of: Product, color: str = "black", **fields: Any) -> ProductImage:
    made = ProductImage(product=of, **fields)
    made.image.save(f"{color}.png", ContentFile(picture(color)), save=False)
    made.save()
    return made


def file_of(images: str, sku: str = "cup", **cells: Any) -> bytes:
    return csv_file(["sku", "images", *cells], [sku, images, *cells.values()])


def of(this: Product) -> list[tuple[str, bool]]:
    """(where it is from, or its file, and whether it is the main one) of each
    picture, as a shopper sees them."""
    return [
        (each.source_url or str(each.image.name), each.is_main)
        for each in this.images.order_by("-is_main", "sort_order", "pk")
    ]
