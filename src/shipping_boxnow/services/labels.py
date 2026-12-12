"""Fetching BoxNow's parcel labels."""

from __future__ import annotations

import io
import logging
import zipfile
from collections.abc import Iterable
from typing import Any

from django.core import cache as django_cache

from shipping_boxnow import client as boxnow_client
from shipping_boxnow.exceptions import (
    BoxNowError,
)
from shipping_boxnow.models import (
    BoxNowShipment,
)

logger = logging.getLogger(__name__)


# Label cache TTL in seconds (1 hour).
_LABEL_CACHE_TTL = 3600


class BoxNowLabels:
    """Fetching BoxNow's parcel labels."""

    @classmethod
    def fetch_label_bytes(cls, shipment: BoxNowShipment) -> bytes:
        """
        Return the PDF label bytes for a parcel, using the Django cache
        to avoid repeated downloads.

        Cache key: ``boxnow:label:{parcel_id}``
        TTL:       1 hour (labels don't change once printed).

        Args:
            shipment: The shipment whose label to fetch.

        Returns:
            Raw PDF bytes.

        Raises:
            BoxNowError: The shipment has no parcel id yet.
            BoxNowAPIError: The BoxNow API returned an error.
        """
        if not shipment.parcel_id:
            raise BoxNowError(
                "Cannot fetch a label before the parcel is created."
            )
        cache_key = f"boxnow:label:{shipment.parcel_id}"
        cached: bytes | None = django_cache.cache.get(cache_key)
        if cached is not None:
            return cached

        logger.info(
            "fetch_label_bytes: cache miss for parcel_id=%s — "
            "fetching from BoxNow",
            shipment.parcel_id,
        )
        label_bytes: bytes = boxnow_client.BoxNowClient().fetch_parcel_label(
            shipment.parcel_id
        )
        django_cache.cache.set(cache_key, label_bytes, timeout=_LABEL_CACHE_TTL)
        return label_bytes

    @staticmethod
    def label_filename(shipment: BoxNowShipment) -> str:
        """The file name a parcel's voucher PDF is downloaded under."""
        return f"boxnow-voucher-{shipment.parcel_id}.pdf"

    @classmethod
    def fetch_labels_zip(
        cls, shipments: Iterable[BoxNowShipment]
    ) -> tuple[bytes, list[dict[str, Any]]]:
        """Bundle the voucher PDFs for ``shipments`` into one zip archive.

        One :meth:`fetch_label_bytes` call per parcel (each cached for an
        hour), stored under :meth:`label_filename`. A shipment with no
        ``parcel_id`` is left out: BoxNow has no voucher for it yet.

        A label that fails is collected and reported, never raised, so
        one bad parcel does not stop the others. Returns
        ``(zip_bytes, failures)``; ``zip_bytes`` is empty when no label
        was bundled.
        """
        buffer = io.BytesIO()
        bundled = 0
        failures: list[dict[str, Any]] = []

        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for shipment in shipments:
                if not shipment.parcel_id:
                    continue
                try:
                    pdf = cls.fetch_label_bytes(shipment)
                except Exception as exc:
                    logger.exception(
                        "fetch_labels_zip: parcel %s (order #%s) could not "
                        "be fetched — continuing with the rest",
                        shipment.parcel_id,
                        shipment.order_id,
                    )
                    failures.append(
                        {
                            "shipment_id": shipment.pk,
                            "order_id": shipment.order_id,
                            "parcel_id": shipment.parcel_id,
                            "error": str(exc),
                        }
                    )
                    continue
                archive.writestr(cls.label_filename(shipment), pdf)
                bundled += 1

        if not bundled:
            return b"", failures
        return buffer.getvalue(), failures
