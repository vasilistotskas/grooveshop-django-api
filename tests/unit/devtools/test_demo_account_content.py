"""The demo accounts' datasets and the settings that publish them.

The fixtures have to point at products that EXIST (a renamed slug leaves
the account with no order history and the seeder skips silently), and
the two accounts' credentials have to differ and be published as
``showcase_settings``.
"""

from __future__ import annotations

from django.conf import settings as django_settings
from django.contrib.auth.password_validation import validate_password
from django.test import TestCase

from b2b.validators import is_valid_greek_vat
from core.store_settings import PUBLIC_SETTING_KEYS
from devtools.demo_account import content as account_content
from devtools.demo_account import seeding as account_seeding
from devtools.demo_catalogue import PRODUCTS
from notification.enum import (
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationTypeEnum,
)
from pay_way.enum.settlement import PaySettlement
from shipping.demo import FINAL_STATES
from tenant.features import preference_setting_keys


class TestDataset(TestCase):
    def test_every_favourite_is_a_real_product(self):
        slugs = {row.slug for row in PRODUCTS}
        for slug in account_content.FAVOURITE_SLUGS:
            assert slug in slugs, f"{slug} is not in the demo catalogue"

    def test_every_ordered_product_is_real(self):
        slugs = {row.slug for row in PRODUCTS}
        for order in account_content.ORDERS:
            assert order.items, "an order with no lines renders as nothing"
            for slug, quantity in order.items:
                assert slug in slugs, f"{slug} is not in the demo catalogue"
                assert quantity >= 1, slug

    def test_orders_are_backdated_and_distinct(self):
        """``days_ago`` doubles as the fixture's identity.

        ``_seed_orders`` matches on ``metadata__demo_seed``, so two
        orders sharing a value would collapse into one on a re-run.
        """
        days = [order.days_ago for order in account_content.ORDERS]
        assert all(day > 0 for day in days), days
        assert len(set(days)) == len(days), days

    def test_orders_cover_the_statuses_worth_showing(self):
        """A history of four identical rows demonstrates nothing: the
        order list renders tracking, payment state and cancellation
        differently."""
        statuses = {order.status for order in account_content.ORDERS}
        assert {"COMPLETED", "SHIPPED", "CANCELED"} <= statuses

    def test_every_fixture_is_a_state_a_real_order_can_hold(self):
        """``complete_paid_delivered_orders`` moves DELIVERED + paid to
        COMPLETED within the hour, so a DELIVERED fixture only re-entered
        the state machine; and a paid order always owes its money through
        a settlement that can collect it."""

        settlements = {value for value, _label in PaySettlement.choices}
        for order in account_content.ORDERS:
            assert order.status != "DELIVERED", order
            assert order.settlement in settlements, order

    def test_points_ledger_reads_as_a_story(self):
        kinds = {row.transaction_type for row in account_content.POINTS}
        assert {"BONUS", "EARN", "REDEEM"} <= kinds
        total = sum(row.points for row in account_content.POINTS)
        assert total > 0, "a negative balance is not a showcase"

    def test_the_two_accounts_are_distinct(self):
        assert account_content.RETAIL_EMAIL != account_content.B2B_EMAIL
        assert account_content.RETAIL_PASSWORD != account_content.B2B_PASSWORD

    def test_passwords_survive_django_validators(self):

        for password in (
            account_content.RETAIL_PASSWORD,
            account_content.B2B_PASSWORD,
        ):
            # A published password that the validators reject could not
            # be set by the seeder in the first place.
            validate_password(password)


class TestShowcaseSettings(TestCase):
    def test_every_key_is_a_declared_store_setting(self):
        declared = {
            entry["name"] for entry in django_settings.EXTRA_SETTINGS_DEFAULTS
        }
        for name in account_seeding.showcase_settings():
            assert name in declared, f"{name} is not an EXTRA_SETTINGS default"

    def test_every_key_is_published_to_the_storefront(self):
        """The login card reads the credentials from ``/settings/public``
        and its on switch from ``TenantConfig.preferences``; a key that
        reaches the storefront by neither makes the card fail closed and
        render nothing at all."""
        published = PUBLIC_SETTING_KEYS | preference_setting_keys()
        for name in account_seeding.showcase_settings():
            assert name in published, name

    def test_the_settings_match_the_accounts_that_are_seeded(self):
        values = account_seeding.showcase_settings()
        assert values["DEMO_ACCOUNT_EMAIL"] == account_content.RETAIL_EMAIL
        assert (
            values["DEMO_ACCOUNT_PASSWORD"] == account_content.RETAIL_PASSWORD
        )
        assert values["DEMO_ACCOUNT_B2B_EMAIL"] == account_content.B2B_EMAIL
        assert (
            values["DEMO_ACCOUNT_B2B_PASSWORD"] == account_content.B2B_PASSWORD
        )


class TestRicherAccountDataset(TestCase):
    """The shape of the shopper's history, without a database."""

    def test_fourteen_orders_across_the_statuses_a_shop_has(self):
        assert len(account_content.ORDERS) == 14
        statuses = {order.status for order in account_content.ORDERS}
        assert {
            "PROCESSING",
            "SHIPPED",
            "COMPLETED",
            "CANCELED",
            "RETURNED",
            "REFUNDED",
        } <= statuses

    def test_every_order_that_shipped_carries_a_carrier_row(self):
        for order in account_content.ORDERS + account_content.WHOLESALE_ORDERS:
            if order.status in {"SHIPPED", "RETURNED", "REFUNDED"}:
                assert order.shipment is not None, order
        carriers = {
            order.shipment.carrier
            for order in account_content.ORDERS
            if order.shipment
        }
        assert carriers == {"acs", "boxnow"}

    def test_a_shipment_ends_in_a_state_its_order_can_hold(self):
        delivered = {"delivered"}
        for order in account_content.ORDERS + account_content.WHOLESALE_ORDERS:
            shipment = order.shipment
            if shipment is None:
                continue
            if order.status == "COMPLETED":
                assert shipment.state in delivered, order
            if order.status == "SHIPPED":
                assert shipment.state not in delivered | {"returned"}, order
            if order.status in {"RETURNED", "REFUNDED"}:
                assert shipment.state == "returned", order

    def test_vouchers_are_unique_and_unmistakably_fake(self):
        vouchers = [
            order.shipment.voucher
            for order in account_content.ORDERS
            + account_content.WHOLESALE_ORDERS
            if order.shipment
        ]
        assert len(vouchers) == len(set(vouchers))
        for voucher in vouchers:
            assert voucher.startswith("DEMO"), voucher
            assert len(voucher) <= 20, "AcsShipment.voucher_no is 20 wide"

    def test_in_flight_parcels_are_the_newest_so_tracking_stays_fresh(self):

        newest_final = min(
            order.days_ago
            for order in account_content.ORDERS
            if order.shipment and order.shipment.state in FINAL_STATES
        )
        for order in account_content.ORDERS:
            if order.shipment and order.shipment.state not in FINAL_STATES:
                assert order.days_ago < newest_final, order

    def test_a_cash_order_is_courier_cash_and_a_locker_order_is_boxnow(self):
        for order in account_content.ORDERS:
            if order.shipment and order.shipment.carrier == "boxnow":
                assert order.settlement in {"online", "carrier_terminal"}
                assert order.shipment.locker_id
            if order.settlement == "courier_cash":
                assert order.shipment and order.shipment.carrier == "acs"

    def test_there_is_a_cyprus_address_and_a_cyprus_order(self):
        assert {a.country for a in account_content.ADDRESSES} == {"GR", "CY"}
        cyprus = [o for o in account_content.ORDERS if o.country == "CY"]
        assert cyprus
        for order in cyprus:
            assert order.shipment and order.shipment.destination_country == "CY"

    def test_one_order_redeems_a_coupon_and_one_spends_the_gift_card(self):
        assert sum(1 for o in account_content.ORDERS if o.promotion_code) == 1
        assert sum(1 for o in account_content.ORDERS if o.gift_card) == 1
        assert (
            account_content.GIFT_CARD_SPENT < account_content.GIFT_CARD_AMOUNT
        )
        assert (
            account_content.GIFT_CARD_BALANCE
            == account_content.GIFT_CARD_AMOUNT
            - account_content.GIFT_CARD_SPENT
        )

    def test_the_points_ledger_makes_the_account_silver(self):
        kinds = {row.transaction_type for row in account_content.POINTS}
        assert {"BONUS", "EARN", "REDEEM"} <= kinds
        xp = sum(r.points for r in account_content.POINTS if r.points > 0)
        balance = sum(r.points for r in account_content.POINTS)
        assert xp >= 4000, "level 5 is where Silver starts"
        assert 0 < balance < xp
        descriptions = [
            (r.transaction_type, r.description) for r in account_content.POINTS
        ]
        orders = {o.days_ago for o in account_content.ORDERS}
        for row in account_content.POINTS:
            if row.order is not None:
                assert row.order in orders, row
        assert len({d for d in descriptions if d[0] != "EARN"}) == len(
            [d for d in descriptions if d[0] != "EARN"]
        )

    def test_five_notifications_some_read(self):

        rows = account_content.NOTIFICATIONS
        assert len(rows) == 5
        assert {r.seen for r in rows} == {True, False}
        orders = {o.days_ago for o in account_content.ORDERS}
        for row in rows:
            assert row.notification_type in NotificationTypeEnum.values
            assert row.kind in NotificationKindEnum.values
            assert row.category in NotificationCategoryEnum.values
            assert row.title_el.strip() and row.title_en.strip()
            assert row.message_el.strip() and row.message_en.strip()
            if row.order is not None:
                assert row.order in orders, row
            else:
                assert row.link.startswith("/"), row

    def test_the_wholesale_business_is_clearly_fake_but_passes_the_checksum(
        self,
    ):

        assert is_valid_greek_vat(account_content.WHOLESALE_VAT_ID)
        assert set(account_content.WHOLESALE_VAT_ID[:-1]) == {"9"}
        assert account_content.WHOLESALE_ORDERS
        for order in account_content.WHOLESALE_ORDERS:
            assert order.settlement in {"online", "courier_cash"}
            assert all(qty >= 6 for _slug, qty in order.items)
        days = [o.days_ago for o in account_content.WHOLESALE_ORDERS]
        assert len(days) == len(set(days))
        slugs = {row.slug for row in PRODUCTS}
        for order in account_content.WHOLESALE_ORDERS:
            for slug, _qty in order.items:
                assert slug in slugs, slug

    def test_the_wholesale_login_is_the_one_the_store_already_publishes(self):
        """No second credential: the profile hangs off the shared login
        ``showcase_settings`` already advertises."""
        values = account_seeding.showcase_settings()
        assert values["DEMO_ACCOUNT_B2B_EMAIL"] == account_content.B2B_EMAIL
        assert (
            values["DEMO_ACCOUNT_B2B_PASSWORD"] == account_content.B2B_PASSWORD
        )
