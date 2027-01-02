"""No courier shipment for an order the shopper still owes online.

Background (prod order 304, 2026-09-24): every order gets its carrier
shipment row at checkout, in ``pending_creation``, and the voucher is
normally minted only once the payment webhook confirms the charge. But
nothing at the mint itself checked payment, and the admin's "Issue ACS
voucher now" could mint for an unpaid card order: a voucher carrying no
cash-on-delivery amount, so the courier hands over goods nobody paid
for, and the mint moves the order to PROCESSING.

Both carriers' choke points now refuse while
``Order.awaits_online_payment`` holds; the tasks report it as a status
(no retry, no "creation failed" alert); the admin buttons say so; and the
stale-shipment digest no longer offers these rows as stranded mints.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import RequestFactory
from django.utils import timezone

from order.accounting.receipt_rules import (
    receipt_issuable,
)
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.managers.order import awaiting_online_payment_q, ships_nothing_q
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping.exceptions import (
    ShipmentAwaitingPaymentError,
    ShipmentNotNeededError,
)
from shipping_acs.admin.shipment import AcsShipmentAdmin
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.tasks.tracking import check_stale_acs_shipments
from shipping_acs.tasks.vouchers import create_acs_voucher_for_order
from shipping_boxnow.admin.shipment import BoxNowShipmentAdmin
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from shipping_boxnow.tasks import create_boxnow_shipment_for_order
from tests.utils.dispatch import assert_published_once

pytestmark = pytest.mark.django_db


def _unpaid_card_order():
    return OrderFactory(
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        pay_way=PayWayFactory.create_online_payment(),
    )


def _paid_card_order():
    return OrderFactory(
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.COMPLETED,
        pay_way=PayWayFactory.create_online_payment(),
    )


def _request():
    request = RequestFactory().post("/", {"_form_submitted": "on"})
    request.user = get_user_model()(id=1, username="staff", is_superuser=True)
    return request


class TestAcsMint:
    def test_refuses_an_unpaid_card_order_without_calling_acs(self):
        order = _unpaid_card_order()
        shipment = AcsShipmentFactory(order=order)
        client = MagicMock()

        with (
            patch("shipping_acs.client.AcsClient", client),
            pytest.raises(ShipmentAwaitingPaymentError),
        ):
            AcsVoucherMinting.create_voucher_for_order(order)

        client.return_value.create_voucher.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.voucher_no is None
        assert shipment.shipment_state == AcsShipmentState.PENDING_CREATION
        # No claim left behind to block the mint the webhook will send.
        assert "mint_started_at" not in (shipment.metadata or {})
        order.refresh_from_db()
        assert order.status == OrderStatus.PENDING

    def test_mints_once_the_card_order_is_paid(self):
        order = _paid_card_order()
        AcsShipmentFactory(order=order)
        client = MagicMock()
        client.return_value.billing_code = "B"
        client.return_value.create_voucher.return_value = {
            "Voucher_No": "9810000001"
        }

        with patch("shipping_acs.client.AcsClient", client):
            shipment = AcsVoucherMinting.create_voucher_for_order(order)

        assert shipment.voucher_no == "9810000001"

    def test_task_reports_awaiting_payment_without_an_alert(
        self, acs_configured_tenant
    ):
        order = _unpaid_card_order()
        AcsShipmentFactory(order=order)

        with (
            patch("shipping_acs.client.AcsClient"),
            patch(
                "shipping.alerts.alert_admins_shipment_creation_failed"
            ) as alert,
        ):
            result = create_acs_voucher_for_order.run(order.id)

        assert result == {"status": "awaiting_payment", "order_id": order.id}
        alert.assert_not_called()


class TestBoxNowMint:
    def test_refuses_an_unpaid_card_order_without_calling_boxnow(self):
        order = _unpaid_card_order()
        shipment = BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )
        client = MagicMock()

        with (
            patch("shipping_boxnow.client.BoxNowClient", client),
            pytest.raises(ShipmentAwaitingPaymentError),
        ):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        client.return_value.create_delivery_request.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.parcel_id is None
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION

    def test_task_reports_awaiting_payment_without_an_alert(
        self, boxnow_configured_tenant
    ):
        order = _unpaid_card_order()
        BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        with (
            patch("shipping_boxnow.client.BoxNowClient"),
            patch(
                "shipping.alerts.alert_admins_shipment_creation_failed"
            ) as alert,
        ):
            result = create_boxnow_shipment_for_order.run(order.id)

        assert result == {"status": "awaiting_payment", "order_id": order.id}
        alert.assert_not_called()


@pytest.mark.assert_english
class TestAdminButtons:
    def test_issue_acs_voucher_now_refuses_and_says_why(self):
        admin = AcsShipmentAdmin(AcsShipment, AdminSite())
        shipment = AcsShipmentFactory(order=_unpaid_card_order())

        with (
            patch(
                "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
            ) as task,
            patch("django.contrib.messages.error") as error,
        ):
            response = admin.issue_voucher_now(_request(), shipment.id)

        task.assert_not_called()
        assert response["HX-Redirect"].endswith("/shipping_acs/acsshipment/")
        message = str(error.call_args.args[1])
        assert f"#{shipment.order_id}" in message
        assert "not been paid" in message

    def test_create_boxnow_parcel_now_refuses_and_says_why(self):
        admin = BoxNowShipmentAdmin(BoxNowShipment, AdminSite())
        shipment = BoxNowShipmentFactory(
            order=_unpaid_card_order(),
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        with (
            patch(
                "shipping_boxnow.tasks.create_boxnow_shipment_for_order.apply_async"
            ) as task,
            patch("django.contrib.messages.error") as error,
        ):
            response = admin.create_parcel_action(_request(), shipment.id)

        task.assert_not_called()
        assert response["HX-Redirect"].endswith(
            f"/shipping_boxnow/boxnowshipment/{shipment.id}/change/"
        )
        assert "not been paid" in str(error.call_args.args[1])

    def test_create_boxnow_parcel_now_dispatches_for_a_payable_order(self):
        admin = BoxNowShipmentAdmin(BoxNowShipment, AdminSite())
        shipment = BoxNowShipmentFactory(
            order=_paid_card_order(),
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        with (
            patch(
                "shipping_boxnow.tasks.create_boxnow_shipment_for_order.apply_async"
            ) as task,
            patch("django.contrib.messages.info"),
        ):
            response = admin.create_parcel_action(_request(), shipment.id)

        assert_published_once(task, [shipment.order_id])
        assert response["HX-Redirect"].endswith(
            f"/shipping_boxnow/boxnowshipment/{shipment.id}/change/"
        )


@pytest.mark.usefixtures("open_email_gates")
class TestStaleDigest:
    def test_an_unpaid_card_order_is_not_a_stranded_mint(
        self, acs_configured_tenant
    ):
        unpaid = AcsShipmentFactory(order=_unpaid_card_order())
        cod = AcsShipmentFactory(
            order=OrderFactory(
                status=OrderStatus.PENDING,
                payment_status=PaymentStatus.PENDING,
                pay_way=PayWayFactory(),
            )
        )
        AcsShipment.objects.filter(pk__in=[unpaid.pk, cod.pk]).update(
            created_at=timezone.now() - timedelta(hours=30)
        )

        with patch(
            "emails.recipients.store_operator_addresses",
            return_value=["ops@example.com"],
        ):
            mail.outbox.clear()
            result = check_stale_acs_shipments.run()

        assert result["alerted"] == 1
        unpaid.refresh_from_db()
        cod.refresh_from_db()
        assert unpaid.stale_alert_sent is False
        assert cod.stale_alert_sent is True
        [message] = mail.outbox
        assert str(cod.order_id) in message.body

    def test_a_refunded_card_order_is_not_waiting_for_its_payment(
        self, acs_configured_tenant
    ):
        """Only an UNSETTLED online order is excused. A refunded one is
        not waiting for money, so its stranded mint is still reported."""

        refunded = AcsShipmentFactory(
            order=OrderFactory(
                status=OrderStatus.PROCESSING,
                payment_status=PaymentStatus.PARTIALLY_REFUNDED,
                pay_way=PayWayFactory.create_online_payment(),
            )
        )
        AcsShipment.objects.filter(pk=refunded.pk).update(
            created_at=timezone.now() - timedelta(hours=30)
        )

        with patch(
            "emails.recipients.store_operator_addresses",
            return_value=["ops@example.com"],
        ):
            mail.outbox.clear()
            result = check_stale_acs_shipments.run()

        assert result["ids"] == [refunded.pk]


def _partially_refunded_card_order():
    """Paid by card, part of it refunded before its voucher exists (#649):
    nothing is owed online, and the rest still ships."""
    return OrderFactory(
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.PARTIALLY_REFUNDED,
        pay_way=PayWayFactory.create_online_payment(),
    )


class TestSettledPaymentGetsItsVoucher:
    """``Order.awaits_online_payment`` was ``not is_paid``, true for every
    settled status but COMPLETED: a partially refunded card order was
    refused its voucher as unpaid, and the admin's remedy said the same."""

    @pytest.mark.parametrize("status", list(PaymentStatus))
    def test_the_property_is_the_queryset_rule_for_every_status(self, status):
        order = OrderFactory(
            payment_status=status,
            pay_way=PayWayFactory.create_online_payment(),
        )

        assert order.awaits_online_payment is (
            Order.objects.filter(
                awaiting_online_payment_q(), pk=order.pk
            ).exists()
        )

    def test_acs_mints_for_a_partially_refunded_card_order(self):
        order = _partially_refunded_card_order()
        AcsShipmentFactory(order=order)
        client = MagicMock()
        client.return_value.billing_code = "B"
        client.return_value.create_voucher.return_value = {
            "Voucher_No": "9810000002"
        }

        with patch("shipping_acs.client.AcsClient", client):
            shipment = AcsVoucherMinting.create_voucher_for_order(order)

        assert shipment.voucher_no == "9810000002"

    def test_boxnow_mints_for_a_partially_refunded_card_order(
        self, boxnow_configured_tenant
    ):
        order = _partially_refunded_card_order()
        BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )
        client = MagicMock()
        client.return_value.create_delivery_request.return_value = {
            "id": "42224",
            "parcels": [{"id": "9219709201"}],
        }

        with patch("shipping_boxnow.client.BoxNowClient", client):
            shipment = BoxNowShipmentCreation.create_shipment_for_order(order)

        assert shipment.parcel_id == "9219709201"


def _card_order(status, payment_status):
    return OrderFactory(
        status=status,
        payment_status=payment_status,
        pay_way=PayWayFactory.create_online_payment(),
    )


class TestAnOrderThatShipsNothingGetsNoShipment:
    """Canceled, refunded as an order, or paid back in full (a full refund
    leaves the order PROCESSING): no courier shipment. ``awaits_online_
    payment`` used to refuse these by accident, as "unpaid"; with it now
    reading the settled statuses, ``Order.ships_nothing`` refuses them by
    name (#649)."""

    @pytest.mark.parametrize("settlement", [*PaySettlement, None])
    def test_the_rule(self, settlement):
        """The one-row form and the queryset's, for every status: a payment
        that went back whole is nobody's payment, whatever the pay way (an
        order changed to cash and paid online all the same, a transfer
        refunded before it left). One that was canceled says so of an online
        order only: a cash order's is canceled when its parcel came back."""
        pay_way = settlement and PayWayFactory(settlement=settlement)
        order = OrderFactory(num_order_items=0, pay_way=pay_way)

        found = set()
        for status in OrderStatus:
            for payment_status in PaymentStatus:
                Order.objects.filter(pk=order.pk).update(
                    status=status, payment_status=payment_status
                )
                row = Order.objects.get(pk=order.pk)
                assert row.ships_nothing is (
                    Order.objects.filter(ships_nothing_q(), pk=row.pk).exists()
                )
                if row.ships_nothing:
                    found.add((status, payment_status))

        assert found == {
            (status, payment_status)
            for status in OrderStatus
            for payment_status in PaymentStatus
            if status in (OrderStatus.CANCELED, OrderStatus.REFUNDED)
            or payment_status == PaymentStatus.REFUNDED
            or (
                settlement == PaySettlement.ONLINE
                and payment_status == PaymentStatus.CANCELED
            )
        }

    @pytest.mark.parametrize(
        ("status", "payment_status"),
        [
            # Canceled unpaid: Order.save settles the payment to CANCELED.
            (OrderStatus.CANCELED, PaymentStatus.CANCELED),
            # Canceled after payment: the cancel's refund.
            (OrderStatus.CANCELED, PaymentStatus.REFUNDED),
            # Refunded in full, still PROCESSING.
            (OrderStatus.PROCESSING, PaymentStatus.REFUNDED),
        ],
    )
    def test_acs_refuses_without_calling_acs(self, status, payment_status):
        order = _card_order(status, payment_status)
        AcsShipmentFactory(order=order)
        client = MagicMock()

        with (
            patch("shipping_acs.client.AcsClient", client),
            pytest.raises(ShipmentNotNeededError),
        ):
            AcsVoucherMinting.create_voucher_for_order(order)

        client.return_value.create_voucher.assert_not_called()

    def test_acs_refuses_before_it_needs_the_stores_credentials(self):
        """No ACS credentials are bound here: an order that ships nothing
        is refused as such, not as a store missing its configuration."""

        order = _card_order(OrderStatus.CANCELED, PaymentStatus.REFUNDED)
        AcsShipmentFactory(order=order)

        with pytest.raises(ShipmentNotNeededError):
            AcsVoucherMinting.create_voucher_for_order(order)

    def test_no_movement_receipt_for_an_order_paid_back_in_full(self):
        """A voucher held for an order refunded in full is not to leave, so
        it issues no receipt with movement indication (CodeRabbit on
        #798)."""

        order = _card_order(OrderStatus.PROCESSING, PaymentStatus.REFUNDED)
        order.document_type = OrderDocumentTypeEnum.RECEIPT.value

        with (
            patch(
                "order.accounting.receipt_rules.movement_receipts_on",
                return_value=True,
            ),
            patch(
                "shipping.services.ShippingService.carrier_holds_the_parcel",
                return_value=True,
            ),
        ):
            assert receipt_issuable(order) is False
            order.payment_status = PaymentStatus.COMPLETED
            assert receipt_issuable(order) is True

    def test_a_retry_after_a_cancel_in_its_backoff_mints_nothing(
        self, acs_configured_tenant
    ):
        """The cancel retired the shipment and refunded the payment while
        the task waited to retry."""

        order = _card_order(OrderStatus.CANCELED, PaymentStatus.REFUNDED)
        AcsShipmentFactory(
            order=order, shipment_state=AcsShipmentState.CANCELED
        )
        client = MagicMock()

        with (
            patch("shipping_acs.client.AcsClient", client),
            patch(
                "shipping.alerts.alert_admins_shipment_creation_failed"
            ) as alert,
        ):
            result = create_acs_voucher_for_order.run(order.id)

        assert result == {"status": "not_needed", "order_id": order.id}
        client.return_value.create_voucher.assert_not_called()
        alert.assert_not_called()

    def test_boxnow_refuses_an_order_paid_back_in_full(
        self, boxnow_configured_tenant
    ):
        order = _card_order(OrderStatus.PROCESSING, PaymentStatus.REFUNDED)
        BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )
        client = MagicMock()

        with (
            patch("shipping_boxnow.client.BoxNowClient", client),
            pytest.raises(ShipmentNotNeededError),
        ):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        client.return_value.create_delivery_request.assert_not_called()


@pytest.mark.assert_english
class TestAdminButtonsForAnOrderThatShipsNothing:
    def test_issue_acs_voucher_now_refuses_a_canceled_order(self):
        admin = AcsShipmentAdmin(AcsShipment, AdminSite())
        shipment = AcsShipmentFactory(
            order=_card_order(OrderStatus.CANCELED, PaymentStatus.CANCELED),
            shipment_state=AcsShipmentState.CANCELED,
        )

        with (
            patch(
                "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
            ) as task,
            patch("django.contrib.messages.error") as error,
        ):
            admin.issue_voucher_now(_request(), shipment.id)

        task.assert_not_called()
        assert "canceled" in str(error.call_args.args[1])
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.CANCELED

    def test_create_boxnow_parcel_now_refuses_a_first_parcel_of_a_canceled_order(
        self,
    ):
        admin = BoxNowShipmentAdmin(BoxNowShipment, AdminSite())
        shipment = BoxNowShipmentFactory(
            order=_card_order(OrderStatus.CANCELED, PaymentStatus.CANCELED),
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        with (
            patch(
                "shipping_boxnow.tasks.create_boxnow_shipment_for_order.apply_async"
            ) as task,
            patch("django.contrib.messages.error") as error,
        ):
            admin.create_parcel_action(_request(), shipment.id)

        task.assert_not_called()
        assert "canceled" in str(error.call_args.args[1])
