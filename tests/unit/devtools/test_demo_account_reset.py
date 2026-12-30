"""The nightly reset rebuilds the accounts and leaves the demo shipments
and the price history as the seed made them."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.utils import timezone

from b2b.models import BusinessProfile
from devtools.demo_account import content as account_content
from devtools.demo_account import reset as account_reset
from devtools.demo_account import seeding as account_seeding
from devtools.demo_store import store
from giftcard.models import GiftCard
from loyalty.models import PointsTransaction, ReadingStreak
from notification.models import Notification, NotificationUser
from order.accounting.invoicing import (
    generate_invoice,
)
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.models import Invoice
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from product.models import Product, ProductReview
from promotion.models.redemption import PromotionRedemption
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment
from shipping_acs.tasks import cod as acs_cod_tasks
from shipping_acs.tasks import tracking as acs_tracking_tasks
from shipping_boxnow import tasks as boxnow_tasks
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.models import BoxNowShipment
from tests.utils.demo_account import prepare_store
from tests.utils.mydata import issuable, mydata_enabled

pytestmark = pytest.mark.usefixtures("no_pdf_engine")


@pytest.mark.django_db
class TestResetRebuildsTheAccounts:
    """The nightly reset wipes what a visitor can change and rebuilds it."""

    @pytest.fixture(autouse=True)
    def _a_demo_store(self, settings):
        with mock.patch(
            "devtools.demo_store.common.current_tenant_is_demo",
            return_value=True,
        ):
            yield

    @staticmethod
    def _counts():

        return {
            "orders": Order.objects.count(),
            "invoices": Invoice.objects.count(),
            "acs": AcsShipment.objects.count(),
            "boxnow": BoxNowShipment.objects.count(),
            "points": PointsTransaction.objects.count(),
            "notifications": Notification.objects.count(),
            "notification_users": NotificationUser.objects.count(),
            "redemptions": PromotionRedemption.objects.count(),
            "ledger": PaymentTransaction.objects.count(),
        }

    def test_reset_converges_and_never_duplicates(
        self, django_capture_on_commit_callbacks
    ):

        prepare_store()
        account_seeding.seed_demo_account()
        first = self._counts()

        mail.outbox = []
        with (
            mock.patch("celery.app.task.Task.apply_async") as dispatched,
            django_capture_on_commit_callbacks(execute=True),
        ):
            account_reset.reset_demo_account()
            account_reset.reset_demo_account()

        assert self._counts() == first
        assert mail.outbox == []
        dispatched.assert_not_called()

    def test_an_order_of_the_shared_account_with_a_ledger_is_wiped_too(self):
        """``PaymentTransaction.order`` is ``PROTECT``; the reset removes a
        ledger with the order it belongs to instead of aborting."""

        prepare_store()
        account_seeding.seed_demo_account()
        user = get_user_model().objects.get(email=account_content.RETAIL_EMAIL)
        visitor_order = Order.objects.filter(user=user).first()
        visitor_row = PaymentTransactionFactory(order=visitor_order)

        account_reset.reset_demo_account()

        assert not PaymentTransaction.objects.filter(pk=visitor_row.pk).exists()
        # What is left is the seed's own: the refunded orders' ledgers.
        assert set(
            PaymentTransaction.objects.values_list("order__status", flat=True)
        ) == {"REFUNDED"}

    def test_reset_clears_the_reading_record(self):
        prepare_store()
        account_seeding.seed_demo_account()
        user = get_user_model().objects.get(email=account_content.RETAIL_EMAIL)
        ReadingStreak.objects.create(user=user, show_badge=True)

        account_reset.reset_demo_account()

        assert not ReadingStreak.objects.filter(user=user).exists()

    def test_a_visitors_changes_are_wiped_and_the_history_comes_back(self):

        prepare_store()
        account_seeding.seed_demo_account()
        user = get_user_model().objects.get(email=account_content.RETAIL_EMAIL)
        before = set(
            Order.objects.filter(user=user).values_list("pk", flat=True)
        )
        ProductReview.objects.create(
            product=Product.objects.first(), user=user, rate=2
        )
        visitor = Notification(kind="INFO")
        visitor.set_current_language("el")
        visitor.title, visitor.message = "x", "y"
        visitor.save()
        NotificationUser.objects.bulk_create(
            [NotificationUser(user=user, notification=visitor)]
        )

        report = account_reset.reset_demo_account()

        assert report["seeded_orders"] == len(account_content.ORDERS)
        after = set(
            Order.objects.filter(user=user).values_list("pk", flat=True)
        )
        assert len(after) == len(account_content.ORDERS)
        assert not (before & after), "the orders are rebuilt, not kept"
        assert not ProductReview.objects.filter(user=user).exists()
        assert not Notification.objects.filter(pk=visitor.pk).exists()
        assert NotificationUser.objects.filter(user=user).count() == 5

    def test_wiping_an_invoice_removes_its_pdf_as_well_as_its_row(self):
        """``Invoice.order`` is PROTECT, so the wipe removes any receipt a
        demo order carries (an earlier seed issued some) before the order
        goes — the row and its PDF."""

        prepare_store()
        account_seeding.seed_demo_account()
        with mydata_enabled(auto_submit=False):
            for order in Order.objects.filter(
                user__email=account_content.RETAIL_EMAIL
            )[:2]:
                generate_invoice(issuable(order))
        invoices = list(Invoice.objects.all())
        storage = invoices[0].document_file.storage
        paths = [invoice.document_file.name for invoice in invoices]
        assert paths and all(storage.exists(path) for path in paths)

        removed = account_reset._delete_invoices(
            list(Order.objects.values_list("pk", flat=True))
        )

        assert removed == len(invoices)
        assert not Invoice.objects.exists()
        assert not any(storage.exists(path) for path in paths)

    def test_the_part_spent_card_stays_part_spent_without_ledger_growth(self):

        prepare_store()
        account_seeding.seed_demo_account()
        card = GiftCard.objects.get(code=account_content.GIFT_CARD_CODE)
        rows = card.transactions.count()

        for _night in range(3):
            account_reset.reset_demo_account()

        card.refresh_from_db()
        assert card.balance.amount == account_content.GIFT_CARD_BALANCE
        assert card.transactions.count() == rows
        assert card.transactions.filter(order__isnull=False).count() == 1

    def test_the_wholesale_profile_survives_the_reset(self):

        prepare_store()
        account_seeding.seed_demo_account()
        pk = BusinessProfile.objects.get(
            user__email=account_content.B2B_EMAIL
        ).pk

        account_reset.reset_demo_account()

        profile = BusinessProfile.objects.get(
            user__email=account_content.B2B_EMAIL
        )
        assert profile.pk == pk
        assert profile.status == "APPROVED"

        assert Order.objects.filter(user=profile.user).count() == len(
            account_content.WHOLESALE_ORDERS
        )

    def test_the_seed_step_ends_where_the_reset_does(self):
        """``seed_demo_store`` and the nightly task must converge: the
        step runs the reset, so an order an older dataset wrote (no
        carrier row, no invoice) is rebuilt rather than kept."""

        prepare_store()
        retail = get_user_model().objects.create(
            email=account_content.RETAIL_EMAIL, is_active=True
        )
        stale = OrderFactory(
            user=retail,
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.COMPLETED,
            num_order_items=1,
            metadata={"demo_seed": 21},
        )

        report = store.seed_demo_account()

        assert report["seeded_orders"] == len(account_content.ORDERS)
        assert not Order.objects.filter(pk=stale.pk).exists()
        assert Order.objects.filter(user=retail).count() == len(
            account_content.ORDERS
        )
        assert AcsShipment.objects.filter(order__user=retail).exists()
        again = store.seed_demo_account()
        assert again["seeded_orders"] == len(account_content.ORDERS)
        assert Order.objects.filter(user=retail).count() == len(
            account_content.ORDERS
        )

    def test_a_demo_login_still_works_after_the_reset(self):

        prepare_store()
        account_seeding.seed_demo_account()
        account_reset.reset_demo_account()

        for email, password in (
            (account_content.RETAIL_EMAIL, account_content.RETAIL_PASSWORD),
            (account_content.B2B_EMAIL, account_content.B2B_PASSWORD),
        ):
            user = get_user_model().objects.get(email=email)
            assert user.check_password(password)


@pytest.mark.django_db
class TestDemoShipmentsAreNeverSwept:
    """Fixture vouchers are invented. If the demo tenant is ever given
    carrier credentials, nothing that calls a carrier or alerts a
    merchant about one may pick them up: every sweep starts from
    ``Shipment.objects.real()``. Each test has a real shipment beside
    the fixtures, so a sweep that selected nothing would not pass."""

    @pytest.fixture(autouse=True)
    def seeded(self, settings):
        with mock.patch(
            "devtools.demo_store.common.current_tenant_is_demo",
            return_value=True,
        ):
            prepare_store()
            account_seeding.seed_demo_account()
            yield

    def test_the_manager_hides_fixtures_and_keeps_real_rows(self):

        real_acs = AcsShipmentFactory(with_voucher=True)
        real_box = BoxNowShipmentFactory(with_parcel=True)

        assert AcsShipment.objects.count() > 1
        assert list(AcsShipment.objects.real()) == [real_acs]
        assert list(BoxNowShipment.objects.real()) == [real_box]

    def test_the_acs_poll_batch_skips_them(self):
        # An open order: the batch also skips a finished one, and
        # OrderFactory picks its status at random.
        real = AcsShipmentFactory(
            with_voucher=True,
            order=OrderFactory(status=OrderStatus.PROCESSING),
        )
        AcsShipment.objects.update(next_poll_at=None)

        with (
            mock.patch("shipping_acs.config.is_configured", return_value=True),
            mock.patch.object(
                acs_tracking_tasks.poll_acs_tracking_one, "apply_async"
            ) as one,
        ):
            acs_tracking_tasks.poll_acs_tracking_batch()

        assert [c.kwargs["args"] for c in one.call_args_list] == [[real.pk]]

    def test_the_boxnow_poll_batch_skips_them(self):
        real = BoxNowShipmentFactory(with_parcel=True)
        BoxNowShipment.objects.update(last_polled_at=None)

        with (
            mock.patch(
                "shipping_boxnow.services.common.is_configured",
                return_value=True,
            ),
            mock.patch.object(
                boxnow_tasks.poll_boxnow_tracking_one, "apply_async"
            ) as one,
        ):
            boxnow_tasks.poll_boxnow_tracking_batch()

        ids = [
            (c.kwargs.get("args") or c.args[0])[0] for c in one.call_args_list
        ]
        assert ids == [real.pk]

    def test_the_stale_alert_never_claims_them(self):
        real = AcsShipmentFactory(with_voucher=True)
        long_ago = timezone.now() - timedelta(days=30)
        AcsShipment.objects.update(last_event_at=long_ago)

        acs_tracking_tasks.check_stale_acs_shipments()

        flagged = set(
            AcsShipment.objects.filter(stale_alert_sent=True).values_list(
                "pk", flat=True
            )
        )
        assert flagged <= {real.pk}
        assert not AcsShipment.objects.filter(
            metadata__has_key="demo_seed", stale_alert_sent=True
        ).exists()

    def test_the_unremitted_cod_alert_skips_them(self):
        assert AcsShipment.objects.filter(
            metadata__has_key="demo_seed",
            shipment_state="delivered",
            cod_amount__gt=0,
        ).exists(), "the fixtures hold a delivered cash-on-delivery parcel"
        long_ago = timezone.now() - timedelta(days=30)
        AcsShipment.objects.update(delivery_date=long_ago)
        real = AcsShipmentFactory(
            with_voucher=True,
            shipment_state="delivered",
            charge_type=AcsChargeType.COD,
            cod_amount=10,
            delivery_date=long_ago,
        )

        rows = acs_cod_tasks._unremitted_cod_rows(older_than_days=1)

        assert [row["voucher_no"] for row in rows] == [real.voucher_no]

    def test_the_unprinted_label_alert_skips_them(self):
        AcsShipment.objects.update(label_printed_at=None)
        real = AcsShipmentFactory(with_voucher=True)

        rows = acs_cod_tasks.unprinted_rows()

        assert [row["voucher_no"] for row in rows] == [real.voucher_no]


class TestPriceHistoryUpkeep(TestCase):
    """The nightly reset keeps the markdowns announced, and purges the
    store's caches only when it had to rebuild one."""

    def test_a_rebuild_purges_the_caches(self):
        with (
            mock.patch(
                "devtools.demo_account.reset.seed_price_history",
                return_value={"rebuilt": 2, "unchanged": 10},
            ),
            mock.patch(
                "devtools.demo_store.purge.purge_caches",
                return_value={"django_keys": 3},
            ) as purge,
        ):
            report = account_reset._restore_price_history()

        purge.assert_called_once()
        assert report == {
            "rebuilt": 2,
            "unchanged": 10,
            "purged_django_keys": 3,
        }

    def test_a_correct_history_purges_nothing(self):
        with (
            mock.patch(
                "devtools.demo_account.reset.seed_price_history",
                return_value={"unchanged": 12},
            ),
            mock.patch("devtools.demo_store.purge.purge_caches") as purge,
        ):
            report = account_reset._restore_price_history()

        purge.assert_not_called()
        assert report == {"unchanged": 12}
