"""The carrier shipment of an order in each state of its voucher, as the
tests of what a voucher locks need them.

``None`` is the row checkout writes before the carrier is asked for a
voucher; the others are what a request, an answer, a cancel and a failure
leave on the row.
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from core.enum import FloorChoicesEnum, LocationChoicesEnum
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from pay_way.factories import PayWayFactory
from shipping.enum import ShippingKind
from shipping.models import ShippingProvider
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.factories import BoxNowShipmentFactory
from user.factories.account import UserAccountFactory

#: Stand for the moment the test runs and for an hour before it (a claim a
#: stopped worker left), in the form each column holds.
NOW = "now"
LONG_AGO = "long ago"
MOMENTS = {NOW: timedelta(0), LONG_AGO: timedelta(hours=1)}
#: A moment inside a metadata list, which :func:`row` does not rewrite.
NOW_ISO = "2026-12-18T10:00:00+00:00"


def row(spec: dict) -> dict:
    """``spec`` with each moment made a time: a timestamp column takes a
    datetime, a key of the shipment's metadata its ISO string."""
    now = timezone.now()

    def at(value, *, iso: bool):
        if not isinstance(value, str) or value not in MOMENTS:
            return value
        moment = now - MOMENTS[value]
        return moment.isoformat() if iso else moment

    return {
        key: (
            {k: at(v, iso=True) for k, v in value.items()}
            if key == "metadata"
            else at(value, iso=False)
        )
        for key, value in spec.items()
    }


#: The shipment row of each state of a voucher, by carrier. ``None`` is the
#: row checkout writes before the carrier is asked for a voucher.
ACS_SHIPMENTS = {
    None: {},
    "live": {"with_voucher": True},
    # A cancel leaves the number on the row.
    "canceled": {
        "with_voucher": True,
        "shipment_state": AcsShipmentState.CANCELED,
    },
    "claim": {"metadata": {"mint_started_at": NOW}},
    # Left by a worker that stopped after the request may have left.
    "expired_claim": {"metadata": {"mint_started_at": LONG_AGO}},
    "unknown": {"voucher_request_unknown_at": NOW},
    # Canceled locally while ACS may still mint (staff cancel the shipment
    # before they resolve the request): no voucher number to be canceled.
    "canceled_claim": {
        "shipment_state": AcsShipmentState.CANCELED,
        "metadata": {"mint_started_at": NOW},
    },
    "canceled_unknown": {
        "shipment_state": AcsShipmentState.CANCELED,
        "voucher_request_unknown_at": NOW,
    },
    # Kept from ACS by the voucher hold: never sent.
    "held": {"voucher_request_held_at": NOW},
}
BOXNOW_SHIPMENTS = {
    None: {},
    "live": {"with_parcel": True},
    "canceled": {
        "with_parcel": True,
        "parcel_state": BoxNowParcelState.CANCELED,
    },
    "claim": {"metadata": {"mint_started_at": NOW}},
    "expired_claim": {"metadata": {"mint_started_at": LONG_AGO}},
    "uncertain": {"metadata": {"creation_uncertain_at": NOW}},
    # BoxNow may hold a parcel nothing local records: the creation was
    # handed to staff, who release it once they have checked.
    "handed_to_staff": {"metadata": {"staff_check_at": NOW}},
    # A parcel created for a canceled shipment that BoxNow would not cancel.
    "canceled_handed_to_staff": {
        "parcel_state": BoxNowParcelState.CANCELED,
        "metadata": {"staff_check_at": NOW},
    },
    # A parcel created after the shipment was canceled, whose cancel at
    # BoxNow has not returned (still running, or its worker stopped).
    "canceled_cancel_pending": {
        "parcel_state": BoxNowParcelState.CANCELED,
        "metadata": {
            "minted_after_cancel": [
                {"parcel_id": "9219709201", "minted_at": NOW_ISO}
            ]
        },
    },
    # The parcel a race minted beside the saved one, recorded for staff; the
    # saved parcel is canceled, this one is not.
    "canceled_with_orphan": {
        "with_parcel": True,
        "parcel_state": BoxNowParcelState.CANCELED,
        "metadata": {
            "orphan_delivery_requests": [
                {"parcel_id": "9219709202", "minted_at": NOW_ISO}
            ]
        },
    },
    # Both of those dealt with: BoxNow canceled the one, staff the other.
    "canceled_resolved": {
        "with_parcel": True,
        "parcel_state": BoxNowParcelState.CANCELED,
        "metadata": {
            "minted_after_cancel": [
                {
                    "parcel_id": "9219709201",
                    "minted_at": NOW_ISO,
                    "canceled_at_boxnow": NOW_ISO,
                }
            ],
            "orphan_delivery_requests": [
                {
                    "parcel_id": "9219709202",
                    "minted_at": NOW_ISO,
                    "staff_resolved_at": NOW_ISO,
                }
            ],
        },
    },
    # The outcome is known: both are cleared.
    "cleared": {
        "metadata": {"mint_started_at": None, "creation_uncertain_at": None}
    },
}


def add_shipment(order: Order, carrier: str | None, state: str | None) -> None:
    """The shipment of ``carrier`` in ``state`` for ``order``; none for an
    order with no carrier."""
    if carrier == "acs":
        AcsShipmentFactory(order=order, **row(ACS_SHIPMENTS[state]))
    elif carrier == "boxnow":
        BoxNowShipmentFactory(order=order, **row(BOXNOW_SHIPMENTS[state]))


#: A valid Greek landline: the factory's random number is not always one,
#: and the form would then refuse the phone instead of the address.
PHONE = "+302101234567"


#: What the factory gives an order, so a test can tell a refusal from a
#: write that went through.
STORED_ADDRESS = {
    "street": "Εγνατίας",
    "street_number": "7",
    "address_line_2": "",
    "city": "Θεσσαλονίκη",
    "zipcode": "54622",
    "floor": FloorChoicesEnum.GROUND_FLOOR.value,
    "location_type": LocationChoicesEnum.HOME.value,
}


def order_with_voucher(
    carrier: str | None, voucher: str | None, **fields
) -> Order:
    """A home-delivery order of ``carrier`` whose voucher is ``voucher``:
    ``"live"``, ``"canceled"`` or ``None`` (the shipment row checkout
    writes, before the carrier is asked for one)."""
    order = OrderFactory.create(
        user=fields.pop("user", None) or UserAccountFactory(),
        phone=PHONE,
        pay_way=PayWayFactory(),
        num_order_items=0,
        shipping_kind=fields.pop("shipping_kind", ShippingKind.HOME_DELIVERY),
        shipping_provider=(
            ShippingProvider.objects.get(code=carrier) if carrier else None
        ),
        **STORED_ADDRESS,
        # What the rules read, so no factory draw decides a test: a
        # receipt, and a status no test depends on unless it names one.
        document_type=fields.pop(
            "document_type", OrderDocumentTypeEnum.RECEIPT
        ),
        status=fields.pop("status", OrderStatus.PROCESSING),
        **fields,
    )
    add_shipment(order, carrier, voucher)
    return order
