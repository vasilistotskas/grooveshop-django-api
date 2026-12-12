"""The parcels BoxNow already holds under an order's ``orderNumber``."""

from __future__ import annotations

from typing import Any, NamedTuple

from shipping_boxnow import client as boxnow_client
from shipping_boxnow.enum import (
    BoxNowParcelState,
    BoxNowPaymentMode,
)
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
)
from shipping_boxnow.models import (
    BoxNowShipment,
)
from shipping_boxnow.services.common import boxnow_order_number, delivery_terms


class ListedParcel(NamedTuple):
    """A parcel BoxNow lists under an order's ``orderNumber``.

    Only what a decision needs: the row also carries the recipient's
    contact details, which are never kept, logged or stored.
    """

    parcel_id: str
    state: BoxNowParcelState
    cancelation_requested: bool
    terms: dict[str, Any]


class BoxNowParcels:
    """The parcels BoxNow already holds under an order's ``orderNumber``."""

    @staticmethod
    def _conflict_is_a_reissue(
        shipment_pk: int, listed: list[ListedParcel]
    ) -> bool:
        """Whether every parcel BoxNow lists is a canceled one this shipment
        had before it was reset for a reissue (``previous_parcels``)."""
        previous = {
            str(entry.get("parcel_id"))
            for entry in (
                BoxNowShipment.objects.filter(pk=shipment_pk)
                .values_list("metadata", flat=True)
                .first()
                or {}
            ).get("previous_parcels", [])
            if entry.get("parcel_id")
        }
        return bool(listed) and all(
            parcel.state == BoxNowParcelState.CANCELED
            and parcel.parcel_id in previous
            for parcel in listed
        )

    @classmethod
    def _live_parcels_at_boxnow(cls, order_id: int) -> list[ListedParcel]:
        """The parcels BoxNow holds under this order's ``orderNumber`` that
        are not ``canceled`` (:meth:`_parcels_at_boxnow`)."""
        return [
            parcel
            for parcel in cls._parcels_at_boxnow(order_id)
            if parcel.state != BoxNowParcelState.CANCELED
        ]

    @classmethod
    def _parcels_at_boxnow(cls, order_id: int) -> list[ListedParcel]:
        """Every parcel BoxNow lists under this order's ``orderNumber``.

        ``GET /api/v1/parcels?orderNumber=`` (API Manual v7.2, §6.5.3,
        p. 45: "Return only parcels related to this order number"), never
        ``q``, which a server account may not use (P417, §5, p. 22).

        - Asked once per payment mode: ``paymentMode`` has "Default
          value: prepaid" (§6.5.3; partner-api-1.68.yaml, ``PaymentMode``),
          so a lookup naming none would not list a COD parcel.
        - Each answer is read page by page through ``pagination.next``
          ("Token to use to get to the next page"; ``limit`` defaults to
          50), until a page names no next one or one already read.
        - ``canceled`` parcels are listed too (:meth:`_live_parcels_at_boxnow`
          leaves them out). One whose cancel was only requested is flagged:
          ``cancelationRequested`` is "True if you or system administrator
          had requested parcel cancelation", and nothing says BoxNow carried
          the cancel out.

        Raises the client's error when BoxNow does not answer, and a
        ``BoxNowAPIError`` when an answer cannot be read: "cannot tell"
        is never "nothing there".
        """
        client = boxnow_client.BoxNowClient()
        order_number = boxnow_order_number(order_id)
        listed: dict[str, ListedParcel] = {}
        for mode in BoxNowPaymentMode.values:
            page_token: str | None = None
            pages_read: set[str] = set()
            while True:
                answer = client.get_parcel_info(
                    order_number=order_number,
                    payment_mode=mode,
                    page_token=page_token,
                )
                rows = answer.get("data")
                if not isinstance(rows, list):
                    raise BoxNowAPIError(
                        200,
                        message=(
                            "BoxNow answered the parcel lookup for "
                            f"orderNumber {order_number} without a parcel "
                            "list."
                        ),
                    )
                for row in rows:
                    parcel = cls._listed_parcel(row, order_number)
                    listed[parcel.parcel_id] = parcel
                pagination = answer.get("pagination")
                next_token = (
                    pagination.get("next")
                    if isinstance(pagination, dict)
                    else None
                )
                if not next_token or str(next_token) in pages_read:
                    break
                page_token = str(next_token)
                pages_read.add(page_token)
        return list(listed.values())

    @staticmethod
    def _listed_parcel(row: Any, order_number: str) -> ListedParcel:
        """One row of the parcel lookup; a refusal when it cannot be read."""
        try:
            parcel_id = str(row["id"])
            state = BoxNowParcelState.from_webhook_event(str(row["state"]))
        except (KeyError, TypeError, ValueError) as exc:
            # Not the row itself: it carries the recipient's contact
            # details, and this message reaches logs and metadata.
            raise BoxNowAPIError(
                200,
                message=(
                    "BoxNow answered the parcel lookup for orderNumber "
                    f"{order_number} with a parcel whose id or state cannot "
                    f"be read ({exc!r})."
                ),
            ) from exc
        return ListedParcel(
            parcel_id=parcel_id,
            state=state,
            cancelation_requested=bool(row.get("cancelationRequested")),
            terms=delivery_terms(row.get("deliveryRequest")),
        )
