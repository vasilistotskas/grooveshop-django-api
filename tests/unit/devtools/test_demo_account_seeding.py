"""What ``seed_demo_account`` writes for the shopper and the buyer."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest import mock

import phonenumbers
import pytest
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.utils import timezone

from b2b.enum import BusinessProfileStatus
from b2b.models import BusinessProfile
from b2b.services import B2BPricingService
from devtools.demo_account import content as account_content
from devtools.demo_account import seeding as account_seeding
from giftcard.enum import GiftCardTransactionKind
from giftcard.models import GiftCard
from loyalty.models.transaction import PointsTransaction
from loyalty.services import LoyaltyService
from notification.models import Notification, NotificationUser
from order.models import Invoice
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.reporting.turnover import figures
from promotion.models.redemption import PromotionRedemption
from region.models import Region
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.models import AcsShipment
from shipping_boxnow.models import BoxNowShipment
from tests.utils.demo_account import prepare_store
from user.factories.account import UserAccountFactory
from user.models.address import UserAddress

pytestmark = pytest.mark.usefixtures("no_pdf_engine")


@pytest.mark.django_db
class TestSeededAccount:
    """What ``seed_demo_account`` writes for the shopper and the buyer."""

    @pytest.fixture(autouse=True)
    def _a_demo_store(self, settings):
        with mock.patch(
            "devtools.demo_store.common.current_tenant_is_demo",
            return_value=True,
        ):
            yield

    @pytest.fixture
    def seeded(self):
        prepare_store()
        return account_seeding.seed_demo_account()

    @staticmethod
    def _retail():

        return get_user_model().objects.get(email=account_content.RETAIL_EMAIL)

    def test_the_shopper_has_fourteen_orders_in_their_states(self, seeded):

        assert seeded["orders"] == 14
        orders = Order.objects.filter(user=self._retail())
        assert orders.count() == 14
        assert {o.status for o in orders} == {
            row.status for row in account_content.ORDERS
        }

    def test_orders_total_what_the_shopper_owed(self, seeded):

        for order in Order.objects.filter(user=self._retail()):
            assert order.amount_due.amount > 0, order.pk
            assert order.amount_due == order.calculate_order_total_amount()
            assert order._payment_consistency_errors() == {}

    def test_shipments_carry_the_state_events_and_tracking_number(self, seeded):

        rows = {
            r.days_ago: r.shipment
            for r in account_content.ORDERS
            if r.shipment is not None
        }
        acs = AcsShipment.objects.filter(order__user=self._retail())
        boxnow = BoxNowShipment.objects.filter(order__user=self._retail())
        assert acs.count() == sum(
            1 for s in rows.values() if s.carrier == "acs"
        )
        assert boxnow.count() == sum(
            1 for s in rows.values() if s.carrier == "boxnow"
        )
        for shipment in acs:
            row = rows[shipment.order.metadata["demo_seed"]]
            assert shipment.voucher_no == row.voucher
            assert shipment.shipment_state == row.state
            assert shipment.order.tracking_number == shipment.voucher_no
            assert shipment.order.shipping_carrier == "acs"
            assert shipment.events.count() >= 1
            assert shipment.last_event_at == max(
                e.event_time for e in shipment.events.all()
            )
        for shipment in boxnow:
            row = rows[shipment.order.metadata["demo_seed"]]
            assert shipment.parcel_id == row.voucher
            assert shipment.parcel_state == row.state
            assert shipment.locker_external_id == row.locker_id
            assert shipment.events.count() >= 2

    def test_an_acs_voucher_collects_cash_only_on_a_cash_order(self, seeded):

        for shipment in AcsShipment.objects.filter(order__user=self._retail()):
            assert shipment.charge_type == AcsChargeType.COD
            if shipment.order.pay_way.settlement == "courier_cash":
                assert shipment.cod_amount == shipment.order.amount_due
                assert shipment.delivery_products == "COD"
            else:
                assert shipment.cod_amount.amount == 0
                assert shipment.delivery_products == ""

    def test_no_shipment_is_stale_or_pollable_into_the_past(self, seeded):
        """``check_stale_acs_shipments`` emails the merchant about a
        non-terminal voucher with no recent event, and the pollers pick
        up anything not polled in 15 minutes — so what is still in
        flight reports within the last day, and finished rows are
        terminal."""

        cutoff = timezone.now() - timedelta(
            days=django_settings.ACS_STALE_SHIPMENT_DAYS
        )
        for model in (AcsShipment, BoxNowShipment):
            for shipment in model.objects.filter(order__user=self._retail()):
                if shipment.is_active:
                    assert shipment.last_event_at > cutoff, shipment
                else:
                    assert shipment.last_event_at <= timezone.now()

    def test_cyprus_address_and_order(self, seeded):

        address = UserAddress.objects.get(
            user=self._retail(), country__alpha_2="CY"
        )
        assert address.city == "Λευκωσία"
        order = Order.objects.get(user=self._retail(), country__alpha_2="CY")
        assert order.city == address.city
        assert order.shipping_kind == "pickup_point"

    def test_one_coupon_is_redeemed_and_priced_into_the_order(self, seeded):

        redemption = PromotionRedemption.objects.get(user=self._retail())
        assert redemption.code.code == "SAVE5"
        assert redemption.amount.amount == Decimal("5.00")
        assert redemption.order.discount_amount == redemption.amount
        assert redemption.order.metadata["promotions"][0]["code"] == "SAVE5"

    def test_the_account_is_silver(self, seeded):

        user = self._retail()
        user.refresh_from_db()
        assert user.loyalty_tier is not None
        assert user.loyalty_tier.safe_translation_getter(
            "name", language_code="en", any_language=True
        ).lower() in {"silver", "ασημένιο"}
        assert LoyaltyService.get_user_level(user) >= 5
        balance = PointsTransaction.objects.get_balance(user)
        assert balance == sum(r.points for r in account_content.POINTS)
        assert PointsTransaction.objects.filter(
            user=user, reference_order__isnull=False
        ).exists()

    def test_five_notifications_three_unread(self, seeded):

        links = NotificationUser.objects.filter(user=self._retail())
        assert links.count() == 5
        assert links.filter(seen=False).count() == 3
        for link in links.select_related("notification"):
            assert link.notification.get_translation("el").title
            assert link.notification.get_translation("en").title

    def test_the_gift_card_is_part_spent_and_linked_to_its_order(self, seeded):

        card = GiftCard.objects.get(code=account_content.GIFT_CARD_CODE)
        assert card.balance.amount == account_content.GIFT_CARD_BALANCE
        spend = card.transactions.get(kind=GiftCardTransactionKind.REDEEM)
        assert spend.amount == -account_content.GIFT_CARD_SPENT
        assert spend.order is not None
        assert spend.order.gift_card_amount.amount == (
            account_content.GIFT_CARD_SPENT
        )

    def test_the_shopper_has_no_receipts(self, seeded):
        """A receipt is a tax document AADE registers; a demo store issues
        none (``MYDATA_ENABLED`` stays off), so no order of the shopper
        carries one."""

        assert not Invoice.objects.filter(order__user=self._retail()).exists()

    def test_the_wholesale_account_is_an_approved_business_on_group_prices(
        self, seeded
    ):

        buyer = get_user_model().objects.get(email=account_content.B2B_EMAIL)
        profile = BusinessProfile.objects.get(user=buyer)
        assert profile.status == BusinessProfileStatus.APPROVED
        assert profile.customer_group is not None
        assert profile.vat_id == account_content.WHOLESALE_VAT_ID
        assert profile.reviewed_at is not None

        orders = Order.objects.filter(user=buyer)
        assert orders.count() == len(account_content.WHOLESALE_ORDERS)
        for order in orders:
            assert order.document_type == "INVOICE"
            assert order.billing_vat_id == account_content.WHOLESALE_VAT_ID
            assert order.billing_company_name == profile.company_name
            assert order.metadata["b2b_pricing"]["group_id"] == (
                profile.customer_group.pk
            )
            assert order.amount_due == order.calculate_order_total_amount()
            for item in order.items.select_related("product"):
                priced = B2BPricingService.resolve_single(
                    item.product, profile.customer_group
                )
                assert item.price == priced.final
        # A business's invoice is issued by hand in timologio: the platform
        # seeds no document for the wholesale buyer.
        assert not Invoice.objects.filter(order__user=buyer).exists()

    def test_a_second_run_writes_nothing(self, seeded):

        before = (
            Order.objects.count(),
            Invoice.objects.count(),
            AcsShipment.objects.count(),
            PointsTransaction.objects.count(),
            Notification.objects.count(),
        )
        report = account_seeding.seed_demo_account()

        for key in (
            "orders",
            "b2b_orders",
            "shipments",
            "points",
            "notifications",
            "redemptions",
            "gift_card_spend",
            "b2b_shipments",
            "b2b_invoices",
            "gift_card",
        ):
            assert not report.get(key), (key, report)
        assert (
            Order.objects.count(),
            Invoice.objects.count(),
            AcsShipment.objects.count(),
            PointsTransaction.objects.count(),
            Notification.objects.count(),
        ) == before

    def test_seeding_is_silent(
        self, django_capture_on_commit_callbacks, settings
    ):
        """No mail, no dispatched task, no WebSocket push, no carrier,
        payment or myDATA request: every row is built directly."""

        prepare_store()
        mail.outbox = []
        with (
            mock.patch("celery.app.task.Task.apply_async") as dispatched,
            mock.patch("requests.sessions.Session.send") as http,
            mock.patch(
                "urllib3.connectionpool.HTTPConnectionPool.urlopen"
            ) as raw,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            account_seeding.seed_demo_account()

        assert mail.outbox == []
        dispatched.assert_not_called()
        http.assert_not_called()
        raw.assert_not_called()
        # Nothing was left to run when a transaction committed either.
        assert callbacks == []

    def test_no_order_history_row_means_no_signal_fired(self, seeded):

        assert not OrderHistory.objects.filter(
            order__in=Order.objects.filter(user=self._retail())
        ).exists()


@pytest.mark.django_db
class TestARefundedOrderHasItsLedger:
    def test_a_refunded_demo_order_is_a_return_in_the_turnover(self):

        prepare_store()
        account_seeding.seed_demo_account()

        refunded = Order.objects.filter(payment_status="REFUNDED")
        assert refunded.exists()
        for order in refunded:
            kinds = set(
                PaymentTransaction.objects.filter(order=order).values_list(
                    "kind", flat=True
                )
            )
            assert kinds == {"CHARGE", "REFUND"}
        today = timezone.localdate()
        [row] = figures(today - timedelta(days=120), today, None)
        assert row.returns_gross > 0

    def test_seeding_again_writes_no_second_ledger(self):

        prepare_store()
        account_seeding.seed_demo_account()
        written = PaymentTransaction.objects.count()

        account_seeding.seed_demo_account()

        assert PaymentTransaction.objects.count() == written


class TestSavedAddressesCanCheckOut(TestCase):
    """The checkout preselects the main saved address and requires a
    region and a valid phone, without rendering either field in
    saved-address mode. A seeded address missing them made «Continue
    to delivery» do nothing for both demo accounts (2026-10-16)."""

    def test_every_row_names_a_seeded_region_of_its_country(self):

        for row in account_content.ADDRESSES:
            assert Region.objects.filter(
                alpha=row.region, country__alpha_2=row.country
            ).exists(), row

    def test_the_phone_is_a_valid_mobile_of_the_country(self):

        for country in {row.country for row in account_content.ADDRESSES}:
            number = phonenumbers.parse(account_seeding._demo_phone(country))
            assert phonenumbers.is_valid_number_for_region(number, country)

    def test_seeded_addresses_carry_both(self):

        user = UserAccountFactory()
        account_seeding._seed_addresses(user)

        addresses = list(user.addresses.all())
        assert len(addresses) == len(account_content.ADDRESSES)
        for address in addresses:
            assert address.region_id, address.title
            assert str(address.phone), address.title
