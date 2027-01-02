"""The ACS shipment row an order gets at checkout."""

from __future__ import annotations

import logging
from typing import Any

from djmoney.money import Money

from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from shipping.enum import ShippingKind
from shipping.utils import compute_total_weight_grams
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.enum.cod_payment_way import AcsCodPaymentWay
from shipping_acs.models import (
    AcsShipment,
    AcsStation,
)

logger = logging.getLogger(__name__)

#: The ``Acs_Delivery_Products`` code of a parcel the courier takes cash for.
_COD_PRODUCT = "COD"


def takes_cash(order: Order) -> bool:
    """Whether the ACS courier takes the money for *order* at the door.

    ``COURIER_CASH`` is ACS's case, and only its own. A
    ``CARRIER_TERMINAL`` pay-way (BoxNow PAY ON THE GO) is settled with
    another carrier and must never put a COD amount on an ACS voucher;
    ``supported_settlements`` keeps it out of an ACS order in the first
    place.
    """
    pay_way = order.pay_way
    return (
        pay_way is not None
        and PaySettlement(pay_way.settlement) == PaySettlement.COURIER_CASH
    )


def set_cash(shipment: AcsShipment, *, taken: bool) -> list[str]:
    """Make the voucher still to be requested for *shipment* one the courier
    takes cash for, or not, and answer the columns to save. The other delivery
    products stay. The sum is written as the voucher is requested
    (``AcsMintClaims._claim_mint``)."""
    products = [
        code
        for product in shipment.delivery_products.split(",")
        if (code := product.strip()) and code != _COD_PRODUCT
    ]
    shipment.delivery_products = ",".join(
        [_COD_PRODUCT, *products] if taken else products
    )
    shipment.cod_amount = Money(0, shipment.cod_amount.currency)
    return ["delivery_products", "cod_amount", "cod_amount_currency"]


def create_shipment_row(
    order: Order,
    *,
    kind: ShippingKind,
    payload: dict[str, Any],
    items: list[tuple[Any, int]] | None = None,
) -> None:
    """Persist the ACS shipment row attached to ``order``.

    Mirrors what order creation did for ACS before the abstraction
    landed: pulls the locker IDs and charge type out of the checkout
    payload and computes the item quantity / weight from the cart line
    items.

    ``Charge_Type`` is **always** COD on the ACS voucher because our
    commercial contract does not enable PREPAID (Charge_Type=1) —
    ACS rejects PREPAID calls with "Μη αποδεκτή τιμή χρέωσης
    μεταφορικών". What the courier collects at the door depends on
    the pay-way: COD pay-ways sync ``cod_amount`` to the order
    total at mint time (see ``AcsVoucherMinting.create_voucher_for_order``);
    online pay-ways (Viva, Stripe) leave it at 0 so the voucher
    mints but nothing is collected on delivery.

    The explicit ``acs_charge_type`` payload key still wins so an
    admin can force a per-order override if the contract ever gets
    PREPAID enabled.

    Idempotent — re-runs are no-ops because the order already has
    a row at that point.
    """
    if AcsShipment.objects.filter(order=order).exists():
        return

    external_id = payload.get("acs_station_external_id", "") or ""
    branch_code = payload.get("acs_station_branch", "") or ""
    delivery_kind = order.shipping_kind or kind.value

    # Default to COD because the contract is COD-only; admins can
    # still override per order via the ``acs_charge_type`` payload
    # key. ``Acs_Delivery_Products="COD"`` only goes on the voucher
    # for real COD pay-ways — online-paid orders get a COD voucher
    # with Cod_Ammount=0 but should not carry the COD product flag.
    charge_type = int(payload.get("acs_charge_type") or AcsChargeType.COD)
    cod_payment_way = (
        AcsCodPaymentWay.CASH if charge_type == AcsChargeType.COD else None
    )
    delivery_products = _COD_PRODUCT if takes_cash(order) else ""

    weight_grams = 0
    if items is not None:
        weight_grams = compute_total_weight_grams(list(items))

    # ACS ``Item_Quantity`` is the number of **physical parcels**
    # in the shipment — NOT the number of cart line items. For a
    # shop that bundles every order into one box (the default
    # ours operates under), this is always ``1``. When we sent
    # ``sum(cart quantities)`` instead, ACS interpreted it as a
    # multi-parcel shipment and ``get_multipart_vouchers`` minted
    # one child voucher per "piece" (parent + N-1 children) —
    # see order #56, which produced 3 vouchers for a 3-item cart.
    #
    # ACS PDF p.8 also explicitly forbids ``Item_Quantity > 1``
    # for Smartpoint pickup, so a single hard default of 1 is
    # safe everywhere; the Smartpoint clamp the previous version
    # carried is now redundant.
    #
    # Admins who genuinely ship in multiple parcels can pass
    # ``acs_item_quantity`` in the order payload to override
    # per-order — same admin-override hatch we use for
    # ``acs_charge_type``. Lesson from the PREPAID-leak incident:
    # the serializer field for that override MUST NOT carry a
    # default (any default leaks past this fallback because
    # truthy values short-circuit ``or``).
    raw_qty = payload.get("acs_item_quantity")
    try:
        item_quantity = int(raw_qty) if raw_qty is not None else 1
    except TypeError, ValueError:
        item_quantity = 1
    item_quantity = max(item_quantity, 1)

    station = None
    if external_id:
        # external_id is the AREA station code shared by every
        # locker in that area — the (external_id, branch_code)
        # pair identifies the actual locker the customer picked.
        # Fall back to code-only matching for payloads without a
        # branch (physical-shop pickups, stale clients); the
        # voucher itself always uses the raw payload values, so
        # this FK is informational either way.
        station = (
            AcsStation.objects.filter(
                external_id=external_id, branch_code=branch_code
            ).first()
            or AcsStation.objects.filter(external_id=external_id).first()
        )

    AcsShipment.objects.create(
        order=order,
        station_destination=station,
        station_destination_external_id=external_id,
        station_branch_destination=branch_code,
        delivery_kind=delivery_kind,
        charge_type=charge_type,
        cod_payment_way=cod_payment_way,
        delivery_products=delivery_products,
        weight_grams=weight_grams,
        item_quantity=item_quantity,
    )
