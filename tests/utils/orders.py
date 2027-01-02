"""Orders whose payment method is part of what a test means.

``OrderFactory`` picks an existing pay way at random. Tests of a courier
voucher mean a cash-on-delivery order: an online pay way with a pending
payment is an unpaid order, which the carriers refuse to ship
(``ShipmentAwaitingPaymentError``). Left to the draw, those tests passed
or failed with the pay way the database happened to return.

They build no order lines unless asked (``num_order_items``): the
carriers read the shipment's weight and the order's amounts, and each
random line costs a full product graph.
"""

from __future__ import annotations

from decimal import Decimal

from django import forms
from django.contrib import admin
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.db.models import Model
from django.test import Client, RequestFactory
from djmoney.money import Money

from cart.factories import CartFactory, CartItemFactory
from country.factories import CountryFactory
from order.admin.order import OrderAdmin
from order.checkout.service import CheckoutService
from order.enum.status import OrderStatus
from order.factories.order import OrderFactory
from order.models import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.ledger_entries import LedgerEntries
from order.payments.viva_provider import VivaWalletPaymentProvider
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from pay_way.models import PayWay
from product.factories import ProductFactory
from shipping_acs.models import AcsShipment
from shipping_boxnow.models import BoxNowShipment
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import form_data
from tests.utils.checkout import priced
from tests.utils.legal import checkout_acceptance
from tests.utils.shipping import enable_rate
from user.factories.account import UserAccountFactory


def checkout_order(
    settlement: PaySettlement, *, gift_card_codes: list[str] | None = None
) -> Order:
    """An order a guest places through ``CheckoutService`` with a free pay way
    that settles as ``settlement``: the writer every shopper's order goes
    through."""
    country = CountryFactory()
    enable_rate(country)
    cart = CartFactory(is_guest=True)
    cart.items.all().delete()
    CartItemFactory(
        cart=cart,
        product=ProductFactory(
            stock=10,
            price=Money(Decimal("10.00"), "EUR"),
            discount_percent=Decimal(0),
            active=True,
        ),
        quantity=1,
    )
    return CheckoutService.create_order_from_cart(
        **priced(
            legal_acceptance=checkout_acceptance(),
            gift_card_codes=gift_card_codes,
            cart=cart,
            shipping_address={
                "first_name": "Maria",
                "last_name": "Papadopoulou",
                "email": "maria@example.com",
                "street": "Ermou",
                "street_number": "1",
                "city": "Athens",
                "zipcode": "10563",
                "country_id": country.alpha_2,
                "phone": "+306900000000",
                "shipping_kind": "home_delivery",
            },
            pay_way=PayWayFactory(
                settlement=settlement,
                active=True,
                cost=Money(Decimal(0), "EUR"),
                free_threshold=Money(Decimal(0), "EUR"),
            ),
            user=None,
        )
    )


def pay_way_for(settlement: PaySettlement) -> PayWay:
    """A new active pay way that settles as ``settlement``."""
    return PayWayFactory.create(settlement=settlement)


def switch_pay_way(order, settlement: PaySettlement) -> None:
    """Staff re-point an order to another pay way after it was placed (an
    unpaid online order moved to bank transfer): the column the admin's
    change form saves. What the order was placed under does not move."""
    order.pay_way = pay_way_for(settlement)
    order.save(update_fields=["pay_way"])


def pay_by_card(order: Order) -> PaymentTransaction:
    """Viva captures all that *order* costs, which settles it."""
    charge, _ = LedgerEntries.record_charge(
        order,
        amount=order.amount_due,
        provider=VivaWalletPaymentProvider.code,
        reference=f"viva-{order.pk}",
    )
    LedgerEntries.mark_paid(order, payment_method=charge.provider)
    return charge


def courier_cash_pay_way() -> PayWay:
    """The cash-on-delivery pay way the courier collects, created once."""
    existing = PayWay.objects.filter(
        settlement=PaySettlement.COURIER_CASH, active=True
    ).first()
    if existing is not None:
        return existing
    return PayWayFactory.create(
        active=True,
        provider_code="cash_on_delivery",
        settlement=PaySettlement.COURIER_CASH,
    )


def courier_cash_order(**kwargs):
    """An order paid in cash on delivery, so a courier may ship it unpaid.

    PROCESSING unless told otherwise: the factory's random status can be
    CANCELED or REFUNDED, an order that ships nothing
    (``Order.ships_nothing``), which the carriers refuse."""
    kwargs.setdefault("pay_way", courier_cash_pay_way())
    kwargs.setdefault("status", OrderStatus.PROCESSING)
    kwargs.setdefault("num_order_items", 0)
    return OrderFactory(**kwargs)


def carrier_terminal_pay_way() -> PayWay:
    """BoxNow PAY ON THE GO, paid at the locker machine, created once."""
    existing = PayWay.objects.filter(
        settlement=PaySettlement.CARRIER_TERMINAL, active=True
    ).first()
    if existing is not None:
        return existing
    return PayWayFactory.create_carrier_terminal_payment()


def carrier_terminal_order(**kwargs):
    """An order paid at the BoxNow locker, so a parcel may ship it unpaid.

    PROCESSING unless told otherwise: the factory's random status can be
    CANCELED or REFUNDED, an order that ships nothing
    (``Order.ships_nothing``), which the carriers refuse."""
    kwargs.setdefault("pay_way", carrier_terminal_pay_way())
    kwargs.setdefault("status", OrderStatus.PROCESSING)
    kwargs.setdefault("num_order_items", 0)
    return OrderFactory(**kwargs)


def registered_admin(model: type[Model]) -> admin.ModelAdmin:
    """The admin the project registers for ``model``."""
    return admin.site._registry[model]


def _request():
    request = RequestFactory().post("/")
    request.user = get_user_model()(id=1, username="staff", is_superuser=True)
    return request


def posted_form(
    form_class: type[forms.ModelForm], instance: Model, **changes
) -> forms.ModelForm:
    """``form_class`` posted with what it shows for ``instance`` and
    ``changes``: what a staff member's save sends."""
    data = form_data(form_class(instance=instance))
    data.update(changes)
    return form_class(data=data, instance=instance)


def admin_change_form(order: Order, **changes) -> forms.ModelForm:
    """The admin's change form for ``order``, posted with what it shows
    and ``changes``."""
    form_class = OrderAdmin(Order, AdminSite()).get_form(_request(), order)
    return posted_form(form_class, order, **changes)


def shipment_change_form(shipment: Model, **changes) -> forms.ModelForm:
    """The change form of the carrier shipment's own admin page, posted
    with what it shows and ``changes``."""
    shipment_admin = registered_admin(type(shipment))
    form_class = shipment_admin.get_form(_request(), shipment)
    return posted_form(form_class, shipment, **changes)


def shipment_inline_form(
    shipment: AcsShipment | BoxNowShipment, **changes
) -> forms.ModelForm:
    """The form of the carrier shipment's inline on the order's change page,
    posted with what it shows and ``changes``."""
    order_admin = registered_admin(Order)
    (inline,) = (
        candidate
        for candidate in order_admin.get_inline_instances(
            _request(), shipment.order
        )
        if candidate.model is type(shipment)
    )
    form_class = inline.get_formset(_request(), shipment.order).form
    return posted_form(form_class, shipment, **changes)


def staff_client() -> Client:
    """The store admin, signed in as staff, in English."""
    client = Client(headers={"Accept-Language": "en"})
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


def tracking_of(order: Order) -> tuple[str, str, str]:
    """The status, the number and the courier *order* has in the database."""
    return Order.objects.values_list(
        "status", "tracking_number", "shipping_carrier"
    ).get(pk=order.pk)
