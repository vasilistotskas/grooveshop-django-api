"""An order's status and tracking through an AI app: forward only, proposed
for a person, and never where it would overwrite a voucher or ship an order
still waiting for its payment.
"""

from __future__ import annotations

from typing import Any

from django.utils import translation
from rest_framework import status
from rest_framework.exceptions import APIException

from agent.actions import proposals
from agent.actions.areas import REGISTRY
from agent.actions.order_reads import OrderStatusesSerializer
from agent.enum import Tier
from agent.models import AgentChange
from agent.proposal_page import read_proposal
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from order.tasks.shipping_email import (
    SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG,
)
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping.models import ShippingProvider
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from tests.utils.mydata import mydata_enabled
from tests.utils.real_actions import RealActionsTestCase
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory


class OrderActionTestCase(RealActionsTestCase):
    def _order(self, current: OrderStatus, **fields: object) -> Any:
        # The factory draws both at random, and what is said of a payment
        # follows them.
        return OrderFactory(
            **{
                "status": current,
                "payment_status": PaymentStatus.PENDING,
                "pay_way": PayWayFactory(settlement=PaySettlement.COURIER_CASH),
                "num_order_items": 0,
                **fields,
            }
        )

    def _refused(self, name: str, body: dict, code: str) -> None:
        response = self._run(name, body)
        self.assertEqual(
            response.status_code,
            status.HTTP_409_CONFLICT,
            response.content,
        )
        self.assertEqual(response.json()["code"], code)
        self.assertFalse(AgentChange.objects.exists())

    def _effects(self, name: str, body: dict) -> list[str]:
        change = self._proposal(name, body)
        with translation.override("en"):
            return read_proposal(REGISTRY.get(name), change.input).effects

    def _status(self, order: Order) -> str:
        return Order.objects.get(pk=order.pk).status


class TierTests(OrderActionTestCase):
    def test_both_reach_the_customer(self) -> None:
        tiers = {action.name: action.tier for action in REGISTRY}

        self.assertEqual(
            (tiers["set_order_status"], tiers["add_tracking"]),
            (Tier.C, Tier.C),
        )


class StatusTests(OrderActionTestCase):
    def test_a_forward_move_is_made_once_approved(self) -> None:
        order = self._order(OrderStatus.PROCESSING)
        change = self._proposal(
            "set_order_status", {"order": order.pk, "status": "SHIPPED"}
        )
        self.assertEqual(self._status(order), OrderStatus.PROCESSING)

        proposals.apply(change.pk, self.approver)

        self.assertEqual(self._status(order), OrderStatus.SHIPPED)

    def test_a_move_the_order_does_not_allow_is_refused(self) -> None:
        for current, target in (
            (OrderStatus.PENDING, "SHIPPED"),
            (OrderStatus.DELIVERED, "SHIPPED"),
            (OrderStatus.PROCESSING, "PROCESSING"),
            (OrderStatus.CANCELED, "PROCESSING"),
        ):
            order = self._order(current)
            self._refused(
                "set_order_status",
                {"order": order.pk, "status": target},
                "invalid_status_transition",
            )
            self.assertEqual(self._status(order), current)

    def test_the_moves_that_cost_money_are_not_offered(self) -> None:
        order = self._order(OrderStatus.SHIPPED)

        for target in ("CANCELED", "RETURNED", "REFUNDED"):
            response = self._run(
                "set_order_status", {"order": order.pk, "status": target}
            )
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, target
            )

    def test_an_order_moved_since_is_refused(self) -> None:
        order = self._order(OrderStatus.PROCESSING)
        change = self._proposal(
            "set_order_status", {"order": order.pk, "status": "SHIPPED"}
        )
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.CANCELED)

        with self.assertRaises(APIException) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(
            raised.exception.get_codes(), "invalid_status_transition"
        )
        self.assertEqual(self._status(order), OrderStatus.CANCELED)

    def test_the_page_says_what_follows(self) -> None:
        order = self._order(
            OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            pay_way=None,
        )
        change = self._proposal(
            "set_order_status", {"order": order.pk, "status": "PROCESSING"}
        )
        action = REGISTRY.get("set_order_status")

        with translation.override("en"):
            self.assertEqual(
                read_proposal(action, change.input).rows[-1],
                ("Status", "Processing", "Pending"),
            )
            self.assertEqual(
                read_proposal(action, change.input).effects,
                ["Its payment is not recorded as received: Pending."],
            )

    def test_every_move_says_what_is_known_of_the_payment(self) -> None:
        cash = PayWayFactory(settlement=PaySettlement.COURIER_CASH)
        for payment, pay_way, said in (
            (PaymentStatus.COMPLETED, None, "Its payment is received."),
            (
                PaymentStatus.PENDING,
                cash,
                "It is paid on delivery, and not collected yet.",
            ),
            (
                PaymentStatus.PENDING,
                None,
                "Its payment is not recorded as received: Pending.",
            ),
            (
                PaymentStatus.REFUNDED,
                cash,
                "Its payment went back to the customer.",
            ),
        ):
            moves = (
                (
                    OrderStatus.PROCESSING,
                    "set_order_status",
                    {"status": "SHIPPED"},
                ),
                (
                    OrderStatus.SHIPPED,
                    "set_order_status",
                    {"status": "DELIVERED"},
                ),
                (
                    OrderStatus.DELIVERED,
                    "set_order_status",
                    {"status": "COMPLETED"},
                ),
                (
                    OrderStatus.PROCESSING,
                    "add_tracking",
                    {"trackingNumber": "TRK-1", "shippingCarrier": "ELTA"},
                ),
            )
            for current, name, body in moves:
                if (
                    payment == PaymentStatus.REFUNDED
                    and current == OrderStatus.PROCESSING
                ):
                    # Nothing leaves for it: the test below.
                    continue
                with self.subTest(payment=payment, name=name, body=body):
                    order = self._order(
                        current, payment_status=payment, pay_way=pay_way
                    )
                    effects = self._effects(name, {"order": order.pk, **body})
                    self.assertEqual(effects[0], said)

    def test_a_refund_since_refuses_the_move(self) -> None:
        """Of a part, the person was told another thing; of all of it, the
        order is not to be sent."""
        for name, body in (
            ("set_order_status", {"status": "SHIPPED"}),
            (
                "add_tracking",
                {"trackingNumber": "TRK-1", "shippingCarrier": "ELTA"},
            ),
        ):
            for refunded, code in (
                (PaymentStatus.PARTIALLY_REFUNDED, "proposal_stale"),
                (PaymentStatus.REFUNDED, "invalid_status_transition"),
            ):
                with self.subTest(name=name, refunded=refunded):
                    order = self._order(
                        OrderStatus.PROCESSING,
                        payment_status=PaymentStatus.COMPLETED,
                    )
                    change = self._proposal(name, {"order": order.pk, **body})
                    Order.objects.filter(pk=order.pk).update(
                        payment_status=refunded
                    )

                    with self.assertRaises(APIException) as raised:
                        proposals.apply(change.pk, self.approver)

                    self.assertEqual(raised.exception.get_codes(), code)
                    self.assertEqual(
                        self._status(order), OrderStatus.PROCESSING
                    )

    def test_a_voucher_asked_for_since_refuses_the_move(self) -> None:
        """Shipping would end a request the person was not told of."""
        for name, body in (
            ("set_order_status", {"status": "SHIPPED"}),
            (
                "add_tracking",
                {"trackingNumber": "TRK-1", "shippingCarrier": "ELTA"},
            ),
        ):
            with self.subTest(name=name):
                order = self._order(
                    OrderStatus.PROCESSING,
                    tracking_number="",
                    shipping_provider=ShippingProvider.objects.get(code="acs"),
                )
                shipment = AcsShipmentFactory(
                    order=order,
                    voucher_no="9000000001",
                    shipment_state="canceled",
                )
                change = self._proposal(name, {"order": order.pk, **body})
                AcsVoucherRepairs.reset_shipment_for_remint(shipment)

                with self.assertRaises(APIException) as raised:
                    proposals.apply(change.pk, self.approver)

                self.assertEqual(raised.exception.get_codes(), "proposal_stale")
                self.assertEqual(self._status(order), OrderStatus.PROCESSING)
                shipment.delete()

    def test_an_online_order_paid_back_in_full_does_not_ship(self) -> None:
        for current in (OrderStatus.PENDING, OrderStatus.PROCESSING):
            order = self._order(
                current,
                payment_status=PaymentStatus.REFUNDED,
                pay_way=PayWayFactory.create_online_payment("viva_wallet"),
            )
            target = (
                "PROCESSING" if current == OrderStatus.PENDING else "SHIPPED"
            )
            with self.subTest(current=current):
                self.assertEqual(
                    OrderStatusesSerializer(order).data["next_statuses"], []
                )
                self._refused(
                    "set_order_status",
                    {"order": order.pk, "status": target},
                    "invalid_status_transition",
                )
        self._refused(
            "add_tracking",
            {
                "order": order.pk,
                "trackingNumber": "TRK-1",
                "shippingCarrier": "ELTA",
            },
            "invalid_status_transition",
        )

    def test_the_page_says_what_the_customer_gets(self) -> None:
        self.tenant.loyalty_enabled = True
        self.tenant.save()
        switch_store_settings(LOYALTY_ENABLED=True)
        message = "The customer gets a message about it in their store account."
        points = (
            "The customer can be given the order's loyalty points, and a "
            "referral reward waiting for their first order can be paid."
        )
        for current, target, member_gets in (
            (OrderStatus.PROCESSING, "SHIPPED", [message]),
            (OrderStatus.SHIPPED, "DELIVERED", [message]),
            (OrderStatus.DELIVERED, "COMPLETED", [message, points]),
        ):
            for member in (True, False):
                with self.subTest(target=target, member=member):
                    order = self._order(
                        current,
                        user=UserAccountFactory(num_addresses=0)
                        if member
                        else None,
                        tracking_number="",
                    )
                    effects = self._effects(
                        "set_order_status",
                        {"order": order.pk, "status": target},
                    )
                    self.assertEqual(
                        [line for line in effects if line in (message, points)],
                        member_gets if member else [],
                    )

    def test_the_page_says_whether_the_shipping_email_goes_out(self) -> None:
        tracked = {"tracking_number": "TRK-1", "shipping_carrier": "ELTA"}
        for fields, said in (
            (
                {"tracking_number": "", "shipping_carrier": ""},
                (
                    "The customer is not emailed that it shipped until a "
                    "tracking number is added."
                ),
            ),
            (
                tracked,
                (
                    "The customer is emailed the tracking number, unless your "
                    "store turned that email off."
                ),
            ),
            (
                {
                    **tracked,
                    "metadata": {SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG: True},
                },
                (
                    "The shipping email of this order was sent already, or "
                    "your store had it turned off then, so the customer gets "
                    "no other."
                ),
            ),
        ):
            order = self._order(OrderStatus.PROCESSING, **fields)
            with self.subTest(said=said):
                self.assertEqual(
                    self._effects(
                        "set_order_status",
                        {"order": order.pk, "status": "SHIPPED"},
                    )[1],
                    said,
                )

    def test_the_apps_description_promises_no_email_without_tracking(
        self,
    ) -> None:
        action = REGISTRY.get("set_order_status")
        assert action is not None
        with translation.override("en"):
            self.assertIn(
                "when it ships once it has a tracking number, unless the "
                "store turned that email off",
                str(action.description),
            )

    def test_a_move_no_longer_open_says_nothing_follows(self) -> None:
        for name, start, moved, body in (
            (
                "set_order_status",
                OrderStatus.SHIPPED,
                OrderStatus.DELIVERED,
                {"status": "DELIVERED"},
            ),
            (
                "add_tracking",
                OrderStatus.PROCESSING,
                OrderStatus.DELIVERED,
                {"trackingNumber": "TRK-1", "shippingCarrier": "ELTA"},
            ),
        ):
            with self.subTest(name=name):
                order = self._order(start)
                change = self._proposal(name, {"order": order.pk, **body})
                Order.objects.filter(pk=order.pk).update(status=moved)

                proposal = read_proposal(REGISTRY.get(name), change.input)

                self.assertIsNotNone(proposal.refusal)
                self.assertEqual(proposal.effects, [])


class TrackingTests(OrderActionTestCase):
    def test_a_number_changed_after_the_email_is_not_emailed(self) -> None:
        order = self._order(
            OrderStatus.SHIPPED,
            metadata={SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG: True},
        )

        self.assertEqual(
            self._effects("add_tracking", self._body(order))[1:],
            [
                (
                    "The shipping email of this order was sent already, or "
                    "your store had it turned off then, so the customer gets "
                    "no other."
                )
            ],
        )
        action = REGISTRY.get("add_tracking")
        assert action is not None
        with translation.override("en"):
            self.assertIn(
                "a number changed after it went out is not emailed",
                str(action.description),
            )

    def _body(self, order: Order) -> dict:
        return {
            "order": order.pk,
            "trackingNumber": "TRK-1",
            "shippingCarrier": "ELTA",
        }

    def test_tracking_ships_an_order_in_processing(self) -> None:
        order = self._order(
            OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            document_type=OrderDocumentTypeEnum.RECEIPT,
            user=UserAccountFactory(num_addresses=0),
        )
        change = self._proposal("add_tracking", self._body(order))
        with translation.override("en"), mydata_enabled():
            self.assertEqual(
                read_proposal(
                    REGISTRY.get("add_tracking"), change.input
                ).effects,
                [
                    "Its payment is received.",
                    (
                        "The customer is emailed the tracking number, unless "
                        "your store turned that email off."
                    ),
                    "The order moves to shipped.",
                    (
                        "The customer gets a message about it in their store "
                        "account."
                    ),
                    (
                        "The order's receipt can be issued and sent to "
                        "myDATA when it ships."
                    ),
                ],
            )

        proposals.apply(change.pk, self.approver)

        order = Order.objects.get(pk=order.pk)
        self.assertEqual(
            (order.status, order.tracking_number, order.shipping_carrier),
            (OrderStatus.SHIPPED, "TRK-1", "ELTA"),
        )

    def test_the_receipt_is_named_only_where_the_platform_issues_it(
        self,
    ) -> None:
        receipt = (
            "The order's receipt can be issued and sent to myDATA when it "
            "ships."
        )
        for ready, document, said in (
            (True, OrderDocumentTypeEnum.RECEIPT, True),
            (False, OrderDocumentTypeEnum.RECEIPT, False),
            (True, OrderDocumentTypeEnum.INVOICE, False),
        ):
            with self.subTest(ready=ready, document=document):
                order = self._order(
                    OrderStatus.PROCESSING, document_type=document
                )
                with mydata_enabled(ready=ready):
                    effects = self._effects("add_tracking", self._body(order))
                self.assertEqual(receipt in effects, said)

    def test_an_order_waiting_for_payment_is_not_shipped(self) -> None:
        order = self._order(OrderStatus.PENDING)

        self._refused(
            "add_tracking",
            self._body(order),
            "order_not_ready_for_tracking",
        )
        self.assertEqual(self._status(order), OrderStatus.PENDING)

    def test_an_order_with_a_voucher_keeps_its_number(self) -> None:
        order = self._order(OrderStatus.PROCESSING)
        AcsShipmentFactory(order=order, voucher_no="9000000001")

        self._refused("add_tracking", self._body(order), "order_has_voucher")

    def test_a_canceled_vouchers_number_is_refused_and_never_promised(
        self,
    ) -> None:
        order = self._order(
            OrderStatus.PROCESSING,
            tracking_number="9000000001",
            shipping_carrier="acs",
        )
        AcsShipmentFactory(
            order=order, voucher_no="9000000001", shipment_state="canceled"
        )

        self._refused(
            "add_tracking",
            {
                **self._body(order),
                "trackingNumber": "9000000001",
                "shippingCarrier": "ACS",
            },
            "canceled_voucher_number",
        )
        self.assertEqual(self._status(order), OrderStatus.PROCESSING)
        self.assertEqual(
            self._effects(
                "set_order_status", {"order": order.pk, "status": "SHIPPED"}
            )[1],
            "The customer is not emailed that it shipped until a tracking "
            "number is added.",
        )

    def test_a_number_added_since_is_not_overwritten(self) -> None:
        order = self._order(OrderStatus.SHIPPED)
        change = self._proposal("add_tracking", self._body(order))
        Order.objects.filter(pk=order.pk).update(tracking_number="OTHER")

        with self.assertRaises(APIException) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "proposal_stale")
        self.assertEqual(
            Order.objects.get(pk=order.pk).tracking_number, "OTHER"
        )
