"""The ACS labels, pickup list PDFs and proofs of delivery."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from io import BytesIO
from typing import Any

from django.core import cache as django_cache
from django.utils import timezone
from pypdf import PdfReader, PdfWriter

from core import store_settings
from shipping_acs import client as acs_client
from shipping_acs import config as acs_config
from shipping_acs.exceptions import AcsAPIError
from shipping_acs.models import AcsPickupList, AcsShipment

logger = logging.getLogger(__name__)


_LABEL_CACHE_TTL = 3600  # 1 hour, mirrors BoxNow


class AcsDocuments:
    """The PDFs ACS prints: labels, pickup lists and proofs of
    delivery."""

    @classmethod
    def fetch_label_bytes(cls, shipment: AcsShipment) -> bytes:
        """One voucher's label PDF, as a single download gets it.

        It marks the voucher printed, unless the store turned
        ``ACS_SINGLE_DOWNLOAD_MARKS_PRINTED`` off: then only
        :meth:`fetch_labels_pdf`, the bulk print, does.
        """
        pdf = cls._label_pdf(shipment)
        if store_settings.store_setting("ACS_SINGLE_DOWNLOAD_MARKS_PRINTED"):
            cls._mark_label_printed(shipment)
        return pdf

    @classmethod
    def _label_pdf(cls, shipment: AcsShipment) -> bytes:
        """The PDF label bytes for ``shipment``, cached for 1h.

        The print layout (thermal vs. laser) comes from the ACS
        provider metadata via :func:`acs_config.print_type` so ops
        can switch without a redeploy. The cache key includes the
        print type so flipping the metadata invalidates only the
        layout that changed.
        """

        if not shipment.voucher_no:
            raise AcsAPIError(
                alias="ACS_Print_Voucher",
                error_message=(
                    "Cannot fetch a label before the voucher is created."
                ),
            )
        pt = acs_config.print_type()
        cache_key = f"acs:label:{shipment.voucher_no}:pt{pt}"
        cached = django_cache.cache.get(cache_key)
        if cached:
            return cached

        pdf = acs_client.AcsClient().print_voucher(
            shipment.voucher_no, print_type=pt
        )
        django_cache.cache.set(cache_key, pdf, timeout=_LABEL_CACHE_TTL)
        return pdf

    @staticmethod
    def _mark_label_printed(shipment: AcsShipment) -> None:
        """Record that the store printed this voucher's label.

        Reached from the bulk print and, unless the store turned it off,
        from every single download. Idempotent — the first print wins and
        later views are free.
        """
        if shipment.label_printed_at is not None:
            return
        shipment.label_printed_at = timezone.now()
        shipment.save(update_fields=["label_printed_at", "updated_at"])

    @classmethod
    def fetch_labels_pdf(
        cls, shipments: Iterable[AcsShipment]
    ) -> tuple[bytes, list[dict[str, Any]]]:
        """Merge the labels for ``shipments`` into one printable PDF.

        ACS has no bulk print — ``ACS_Print_Voucher`` takes a single
        ``Voucher_No``, and no other alias in the manual prints more
        than one — so this is N calls, each already cached for an hour
        by :meth:`fetch_label_bytes`, concatenated on our side. One file
        is one print job on the thermal roll, which is the point: ACS
        refuses the daily manifest while ANY voucher on it is unprinted,
        so "print everything outstanding" is the operation that actually
        unblocks a pickup list, and doing it one order at a time is how
        a voucher gets missed.

        A voucher that fails is collected and reported, never raised.
        One bad row must not stop the others from printing — that is the
        exact failure shape this whole path exists to avoid. Returns
        ``(pdf_bytes, failures)``; ``pdf_bytes`` is empty only when every
        voucher failed.
        """

        writer = PdfWriter()
        failures: list[dict[str, Any]] = []

        for shipment in shipments:
            if not shipment.voucher_no:
                failures.append(
                    {
                        "shipment_id": shipment.pk,
                        "order_id": shipment.order_id,
                        "voucher_no": "",
                        "error": "no voucher minted yet",
                    }
                )
                continue
            try:
                pdf = cls._label_pdf(shipment)
                for page in PdfReader(BytesIO(pdf)).pages:
                    writer.add_page(page)
                # After the pages: a label that cannot be merged is not
                # in the file, so it stays unprinted.
                cls._mark_label_printed(shipment)
            except Exception as exc:
                logger.exception(
                    "fetch_labels_pdf: voucher %s (order #%s) could not be "
                    "printed — continuing with the rest",
                    shipment.voucher_no,
                    shipment.order_id,
                )
                failures.append(
                    {
                        "shipment_id": shipment.pk,
                        "order_id": shipment.order_id,
                        "voucher_no": shipment.voucher_no,
                        "error": str(exc),
                    }
                )

        if not writer.pages:
            return b"", failures

        buffer = BytesIO()
        writer.write(buffer)
        logger.info(
            "fetch_labels_pdf: merged %s label page(s), %s failure(s)",
            len(writer.pages),
            len(failures),
        )
        return buffer.getvalue(), failures

    @classmethod
    def fetch_pickup_list_pdf(cls, pickup_list: AcsPickupList) -> bytes:
        """Return the manifest PDF for ``pickup_list``, cached for 1h."""
        cache_key = f"acs:pickup_list:{pickup_list.pickup_list_no}"
        cached = django_cache.cache.get(cache_key)
        if cached:
            return cached
        pdf = acs_client.AcsClient().print_pickup_list(
            mass_number=pickup_list.pickup_list_no,
            pickup_date=pickup_list.issued_at.date().isoformat(),
        )
        django_cache.cache.set(cache_key, pdf, timeout=_LABEL_CACHE_TTL)
        return pdf

    @classmethod
    def fetch_pod(cls, shipment: AcsShipment) -> bytes:
        """Return the proof-of-delivery PDF for ``shipment``."""
        return acs_client.AcsClient().pod_from_reference_no(
            str(shipment.order_id)
        )
