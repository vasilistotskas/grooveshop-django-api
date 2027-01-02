"""What the tests of a changed pay way share."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from djmoney.money import Money

from order.factories.order import OrderFactory
from order.lifecycle.pay_way_change import PayWayChange, change_pay_way
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from pay_way.models import PayWay
from shipping.models import ShippingProvider
from tests.utils.viva import retrieve_transaction
from tests.utils.voucher_states import PHONE, STORED_ADDRESS
from user.factories import UserAccountFactory

LINK = "1111222233334444"
TXN = "e32827bb-03bf-43d1-abe9-593eb5d2cd43"
PENDING, EXPIRED, CANCELED, PAID = 0, 1, 2, 3
OWED = Money(Decimal("25.50"), "EUR")
STAFF = "staff@example.com"


def viva() -> PayWay:
    return PayWayFactory.create_online_payment("viva_wallet", key="VIVA_WALLET")


def stripe_way() -> PayWay:
    return PayWayFactory.create_online_payment("stripe", key="STRIPE")


def cash() -> PayWay:
    return PayWayFactory.create_offline_payment(
        "cod", settlement=PaySettlement.COURIER_CASH, key="PAY_ON_DELIVERY"
    )


def transfer(**kwargs) -> PayWay:
    return PayWayFactory.create_offline_payment(key="BANK_TRANSFER", **kwargs)


def terminal() -> PayWay:
    return PayWayFactory.create_carrier_terminal_payment(
        key="BOX_NOW_PAY_ON_THE_GO"
    )


def an_order(pay_way: PayWay | None, *, courier: str | None = None, **fields):
    """An unpaid order as placed now; an offline one is confirmed by that."""
    metadata = fields.pop("metadata", {})
    order = OrderFactory(
        **{
            "status": "PENDING",
            "payment_status": "PENDING",
            "pay_way": pay_way,
            "payment_id": None,
            "payment_method": "",
            "num_order_items": 1,
            "user": UserAccountFactory(),
            "email": "buyer@example.com",
            "phone": PHONE,
            **STORED_ADDRESS,
            "document_type": "RECEIPT",
            "tracking_number": "",
            "shipping_carrier": "",
            "shipping_kind": "pickup_point"
            if courier == "boxnow"
            else "home_delivery",
            "shipping_provider": ShippingProvider.objects.get(code=courier)
            if courier
            else None,
            "metadata": metadata,
            **fields,
        }
    )
    return Order.objects.select_related("pay_way").get(pk=order.pk)


def with_link(order: Order, *codes: str, minutes: int = 20) -> Order:
    """*order* with Viva payment orders opened for it, the last one payable
    for *minutes* more."""
    order.metadata["viva_order_codes"] = list(codes or [LINK])
    order.payment_hold_expires_at = timezone.now() + timedelta(minutes=minutes)
    order.save(update_fields=["metadata", "payment_hold_expires_at"])
    return order


def change(order: Order, pay_way: PayWay) -> PayWayChange:
    return change_pay_way(order.pk, pay_way.pk, by=STAFF)


def listed(status_id: str, amount: float = 1.0) -> dict[str, tuple[int, dict]]:
    """Viva's answer to the transactions of LINK: one, in *status_id*."""
    return {
        LINK: (
            200,
            {
                "Transactions": [
                    {
                        "TransactionId": TXN,
                        "StatusId": status_id,
                        "Amount": amount,
                        "ParentId": None,
                    }
                ],
                "Success": True,
            },
        )
    }


def paid_at_viva(order: Order, *, short_by: float = 0) -> dict:
    """What ``FakeVivaApi`` needs to answer as Viva does once the buyer paid
    LINK: its state, its transaction, and that transaction by its id."""
    amount = float(order.calculate_order_total_amount().amount) - short_by
    return {
        "payment_orders": {LINK: PAID},
        "by_order_code": listed("F", amount),
        "transactions": {
            TXN: (
                200,
                retrieve_transaction(
                    orderCode=int(LINK),
                    amount=amount,
                    statusId="F",
                    currencyCode="978",
                ),
            )
        },
    }


def row(order: Order) -> dict:
    """Everything stored of *order*."""
    return Order.objects.filter(pk=order.pk).values().get()
