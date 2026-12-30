"""What the nightly reset removes and puts back: guest checkouts, the
visitors' own data, the gift card's balance and the catalogue's stock."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core import mail
from django.core.cache import cache
from django.db.models import Sum
from django.test import override_settings
from django.utils import timezone
from djmoney.money import Money

from builder import data_purge
from builder.models import BuilderReference, ReferenceKind
from devtools.demo_account import content as account_content
from devtools.demo_account import reset as account_reset
from devtools.demo_account import seeding as account_seeding
from devtools.demo_catalogue import PRODUCTS
from devtools.demo_store import common
from giftcard.enum import GiftCardStatus, GiftCardTransactionKind
from giftcard.models import GiftCard, GiftCardTransaction
from giftcard.services import GiftCardService
from notification.models import PushSubscription
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.inventory.stock import StockManager
from order.models import Invoice, RetailCredit, ReturnReceipt
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.stock_log import StockLog
from order.models.stock_reservation import StockReservation
from product.factories.product import ProductFactory
from product.models import Product
from product.models.translation import ProductTranslation
from product.signals import product_back_in_stock
from tests.utils.demo_account import prepare_store
from tests.utils.push import Browser
from user.models import UserAccount
from user.tasks import push_force_logout

pytestmark = pytest.mark.usefixtures("no_pdf_engine")


@pytest.mark.django_db
class TestResetIsSilent:
    """The nightly reset rebuilds fixtures; it must not act like a sale.

    Production 2026-09-25 04:00: every fixture order went through
    ``save()``, so ``order_created`` fired four times — four order
    confirmations and four merchant new-order emails (the demo mail
    backend dropped them), a WebSocket toast and a gateway push each —
    and the queryset "wipe" only soft-deleted, leaving 12 hidden rows.
    """

    @pytest.fixture(autouse=True)
    def _a_demo_store(self):
        # The reset refuses a schema that is not flagged ``is_demo``;
        # the test schema is not a tenant at all.
        with mock.patch(
            "devtools.demo_store.common.current_tenant_is_demo",
            return_value=True,
        ):
            yield

    @staticmethod
    def _catalogue():
        prepare_store()

    def test_reset_sends_no_mail_tells_only_open_pages_leaves_no_residue(
        self, settings, django_capture_on_commit_callbacks
    ):

        self._catalogue()
        account_seeding.seed_demo_account()
        Browser().register(
            UserAccount.objects.get(email=account_content.RETAIL_EMAIL)
        )

        mail.outbox = []
        with (
            mock.patch(
                "celery.app.task.Task.apply_async", autospec=True
            ) as dispatched,
            django_capture_on_commit_callbacks(execute=True),
        ):
            account_reset.reset_demo_account()

        assert mail.outbox == []
        assert not PushSubscription.objects.exists()
        # The one task tells the visitor's open page that its login ended.
        assert [call.args[0].name for call in dispatched.call_args_list] == [
            push_force_logout.name
        ]

        orders = Order.objects.filter(user__email=account_content.RETAIL_EMAIL)
        assert orders.count() == len(account_content.ORDERS)
        # ``handle_order_created`` writes "Order created" into the
        # history; no row at all proves the signal never fired.
        assert not OrderHistory.objects.filter(order__in=orders).exists()

    def test_fixtures_are_internally_consistent(self, settings):

        self._catalogue()
        account_seeding.seed_demo_account()

        by_seed = {
            order.metadata["demo_seed"]: order
            for order in Order.objects.filter(
                user__email=account_content.RETAIL_EMAIL
            ).select_related("pay_way")
        }
        for row in account_content.ORDERS:
            order = by_seed[row.days_ago]
            assert order.pay_way.settlement == row.settlement
            assert order.pay_way_key
            assert order.amount_due.amount > 0
            assert order.amount_due == order.calculate_order_total_amount()
            if row.payment_status in {"COMPLETED", "REFUNDED"}:
                assert order.payment_method == order.pay_way.provider_code
            else:
                assert order.payment_method == ""
            # The model's own payment rule accepts every fixture.
            assert order._payment_consistency_errors() == {}


@pytest.mark.django_db
class TestGuestCheckoutsAreCleared:
    """A visitor's guest checkout on the demo store goes with the reset.

    Prod demo order #1 (2026-09-22) was a guest cash-on-delivery order on
    a store with no carrier: nothing could advance it, the auto-cancel
    only closes online payments, and the account wipe never reached it.
    """

    @staticmethod
    def _guest_order_holding_stock():

        # Outside the seeded catalogue, so ``_restore_demo_stock`` cannot
        # be what puts the stock back.
        product = ProductFactory(
            slug=f"visitor-{uuid.uuid4().hex[:8]}",
            stock=10,
            num_images=0,
            num_reviews=0,
        )
        order = OrderFactory(
            user=None,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            num_order_items=0,
        )
        StockManager.decrement_stock(
            product_id=product.id, quantity=2, order_id=order.id
        )
        reservation = StockReservation.objects.create(
            product=product,
            quantity=1,
            session_id="visitor",
            expires_at=timezone.now() + timedelta(minutes=15),
            order=order,
        )
        return order, product, reservation

    def test_the_guest_order_goes_and_its_stock_comes_back(
        self, settings, django_capture_on_commit_callbacks
    ):

        order, product, reservation = self._guest_order_holding_stock()
        product.refresh_from_db()
        assert product.stock == 8
        TestResetIsSilent._catalogue()
        account_seeding.seed_demo_account()

        mail.outbox = []
        with (
            mock.patch(
                "devtools.demo_store.common.current_tenant_is_demo",
                return_value=True,
            ),
            mock.patch("celery.app.task.Task.apply_async") as dispatched,
            django_capture_on_commit_callbacks(execute=True),
        ):
            report = account_reset.reset_demo_account()

        assert report["guest_orders"] == 1
        assert report["guest_stock_restored"] == 2
        assert not Order.objects.filter(pk=order.pk).exists()
        product.refresh_from_db()
        assert product.stock == 10
        reservation.refresh_from_db()
        assert reservation.consumed is True
        assert mail.outbox == []
        dispatched.assert_not_called()
        # The shared account's fixtures are untouched.
        assert Order.objects.filter(
            user__email=account_content.RETAIL_EMAIL
        ).count() == len(account_content.ORDERS)

    @pytest.mark.usefixtures("demo_tenant")
    def test_restocking_a_sold_out_product_emails_nobody(
        self, settings, django_capture_on_commit_callbacks
    ):
        """A guest who bought the last units leaves the product at 0; the
        reset puts them back WITHOUT the 0 → positive save that fires
        ``product_back_in_stock`` (restock emails to every subscriber)."""

        product = ProductFactory(
            slug=f"sold-out-{uuid.uuid4().hex[:8]}",
            stock=2,
            num_images=0,
            num_reviews=0,
        )
        order = OrderFactory(
            user=None,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            num_order_items=0,
        )
        StockManager.decrement_stock(
            product_id=product.id, quantity=2, order_id=order.id
        )

        mail.outbox = []
        with (
            mock.patch("celery.app.task.Task.apply_async") as dispatched,
            django_capture_on_commit_callbacks(execute=True),
        ):
            account_reset._wipe_guest_checkouts(before=timezone.now())

        product.refresh_from_db()
        assert product.stock == 2
        dispatched.assert_not_called()
        assert mail.outbox == []
        # The restore is still on the audit trail.
        assert StockLog.objects.filter(
            product=product,
            operation_type=StockLog.OPERATION_INCREMENT,
            quantity_delta=2,
        ).exists()

    @pytest.mark.usefixtures("demo_tenant")
    def test_a_guest_order_with_a_payment_ledger_is_cleared_too(self):
        """``PaymentTransaction.order`` is ``PROTECT``: a ledger the reset
        did not remove first would abort the nightly job."""

        order, _product, _reservation = self._guest_order_holding_stock()
        charge = PaymentTransactionFactory(order=order)
        PaymentTransactionFactory(
            order=order,
            charge=charge,
            kind=PaymentTransactionKind.REFUND,
            provider_reference="re_demo",
        )

        account_reset._wipe_guest_checkouts(
            before=order.created_at + timedelta(seconds=1)
        )

        assert not Order.objects.filter(pk=order.pk).exists()
        assert not PaymentTransaction.objects.filter(order_id=order.pk).exists()

    @pytest.mark.usefixtures("demo_tenant")
    def test_a_refunded_guest_receipt_and_its_credit_are_cleared_too(self):
        """``RetailCredit`` is ``PROTECT`` towards the order, the receipt
        and the refund: prod demo CRD-2026-000001..3 aborted the nightly
        reset with ``ProtectedError`` from 2026-10-14 on."""

        order, _product, _reservation = self._guest_order_holding_stock()
        charge = PaymentTransactionFactory(order=order)
        refund = PaymentTransactionFactory(
            order=order,
            charge=charge,
            kind=PaymentTransactionKind.REFUND,
            provider_reference="re_demo",
        )
        invoice = Invoice.objects.create(
            order=order, invoice_number="INV-2026-900001"
        )
        RetailCredit.objects.create(
            order=order,
            invoice=invoice,
            refund=refund,
            credit_number="CRD-2026-900001",
        )

        account_reset._wipe_guest_checkouts(
            before=order.created_at + timedelta(seconds=1)
        )

        assert not Order.objects.filter(pk=order.pk).exists()
        assert not RetailCredit.objects.filter(order_id=order.pk).exists()
        assert not Invoice.objects.filter(order_id=order.pk).exists()
        assert not PaymentTransaction.objects.filter(order_id=order.pk).exists()

    @pytest.mark.usefixtures("demo_tenant")
    def test_a_returned_parcel_s_receipt_is_cleared_too(self):
        """``ReturnReceipt`` is ``PROTECT`` towards the order and its
        receipt, like the credit document."""

        order, _product, _reservation = self._guest_order_holding_stock()
        invoice = Invoice.objects.create(
            order=order, invoice_number="INV-2027-900001"
        )
        ReturnReceipt.objects.create(
            order=order, invoice=invoice, return_number="RET-2027-900001"
        )

        account_reset._wipe_guest_checkouts(
            before=order.created_at + timedelta(seconds=1)
        )

        assert not Order.objects.filter(pk=order.pk).exists()
        assert not ReturnReceipt.objects.filter(order_id=order.pk).exists()

    def test_an_order_placed_after_the_run_began_is_kept(self):

        order, _product, _reservation = self._guest_order_holding_stock()

        account_reset._wipe_guest_checkouts(
            before=order.created_at - timedelta(seconds=1)
        )

        assert Order.objects.filter(pk=order.pk).exists()

    def test_refuses_to_run_on_a_store_that_is_not_a_demo(self):

        order, _product, _reservation = self._guest_order_holding_stock()

        with mock.patch(
            "devtools.demo_store.common.current_tenant_is_demo",
            return_value=False,
        ):
            report = account_reset.reset_demo_account()

        assert report == {"skipped_not_a_demo_tenant": 1}
        assert Order.objects.filter(pk=order.pk).exists()

    def test_the_demo_check_reads_the_tenant_flag(self):
        """The guard itself: a non-demo, non-public schema is refused."""

        # The test database has no Tenant row flagged ``is_demo`` for
        # whatever schema it runs in.
        assert common.current_tenant_is_demo() is False


@pytest.mark.django_db
class TestDemoGiftCardIsRestored:
    """Guests on the demo store may spend the published gift card, and
    the seed never re-issues it; the reset returns it to its issued
    balance through the ledger, never by rewriting history."""

    @pytest.fixture(autouse=True)
    def _a_demo_store(self, settings):
        with mock.patch(
            "devtools.demo_store.common.current_tenant_is_demo",
            return_value=True,
        ):
            yield

    @staticmethod
    def _seeded_card():

        TestResetIsSilent._catalogue()
        account_seeding.seed_demo_account()
        return GiftCard.objects.get(code=account_content.GIFT_CARD_CODE)

    @staticmethod
    def _spend(card, amount: str):
        """What a guest checkout leaves: a REDEEM row on a guest order
        that the reset then deletes."""

        order = OrderFactory(
            user=None,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            num_order_items=0,
        )
        GiftCardTransaction.objects.create(
            gift_card=card,
            kind=GiftCardTransactionKind.REDEEM,
            amount=-Decimal(amount),
            order=order,
            description=f"Order #{order.id}",
        )
        return order

    @staticmethod
    def _ledger_sum(card):

        return card.transactions.aggregate(total=Sum("amount"))["total"]

    def test_a_spent_card_is_back_to_its_issued_balance(
        self, django_capture_on_commit_callbacks
    ):

        card = self._seeded_card()
        order = self._spend(card, "10.00")
        assert (
            card.balance.amount
            == account_content.GIFT_CARD_BALANCE - Decimal("10.00")
        )

        mail.outbox = []
        with (
            mock.patch("celery.app.task.Task.apply_async") as dispatched,
            django_capture_on_commit_callbacks(execute=True),
        ):
            report = account_reset.reset_demo_account()

        card.refresh_from_db()
        assert report["gift_card_restored"] == 1
        assert card.balance.amount == account_content.GIFT_CARD_BALANCE
        # The ledger IS the balance: nothing was overwritten.
        assert self._ledger_sum(card) == account_content.GIFT_CARD_BALANCE
        assert card.is_redeemable
        assert card.status == GiftCardStatus.ACTIVE
        # The spend stays on the card's history, its guest order gone.
        redeem = card.transactions.get(
            kind=GiftCardTransactionKind.REDEEM, order__isnull=True
        )
        assert redeem.amount == -Decimal("10.00")
        assert not Order.objects.filter(pk=order.pk).exists()
        adjust = card.transactions.get(kind=GiftCardTransactionKind.ADJUST)
        assert str(adjust.amount) == "10.00"
        assert mail.outbox == []
        dispatched.assert_not_called()

    def test_a_disabled_and_expired_card_is_active_again(self):

        card = self._seeded_card()
        GiftCard.objects.filter(pk=card.pk).update(
            status=GiftCardStatus.DISABLED,
            expires_at=timezone.now() - timedelta(days=1),
            expiry_reminder_sent_at=timezone.now() - timedelta(days=30),
        )
        # The daily sweep reclaims an expired card's balance.
        GiftCardService.expire_cards()

        account_reset.reset_demo_account()

        card.refresh_from_db()
        assert card.status == GiftCardStatus.ACTIVE
        assert not card.is_expired
        assert card.expiry_reminder_sent_at is None
        assert card.balance.amount == account_content.GIFT_CARD_BALANCE
        assert self._ledger_sum(card) == account_content.GIFT_CARD_BALANCE
        assert card.is_redeemable

    def test_an_untouched_card_gets_no_ledger_row(self):

        card = self._seeded_card()

        report = account_reset.reset_demo_account()

        assert report["gift_card_restored"] == 0
        assert not card.transactions.filter(
            kind=GiftCardTransactionKind.ADJUST
        ).exists()
        assert self._ledger_sum(card) == account_content.GIFT_CARD_BALANCE

    def test_a_card_the_seed_did_not_issue_is_left_alone(self):

        self._seeded_card()
        bought = GiftCardService.issue(Money("30.00", "EUR"))
        self._spend(bought, "30.00")

        account_reset.reset_demo_account()

        bought.refresh_from_db()
        assert bought.balance.amount == 0
        assert bought.transactions.count() == 2

    def test_a_store_that_is_not_a_demo_is_untouched(self):
        card = self._seeded_card()
        self._spend(card, "25.00")

        with mock.patch(
            "devtools.demo_store.common.current_tenant_is_demo",
            return_value=False,
        ):
            report = account_reset.reset_demo_account()

        assert report == {"skipped_not_a_demo_tenant": 1}
        card.refresh_from_db()
        assert card.balance.amount == 0
        assert card.transactions.count() == 3


@pytest.mark.django_db
class TestStockRestoreReachesSearchAndCaches:
    """The reset puts stock back with ``update()``, which sends no
    ``post_save``: the products it brings back must still be reindexed
    (their documents hold ``stock`` and ``in_stock``), purged from every
    surface a product save purges, and purged from the builder pages that
    show them. Still without the save that fires ``product_back_in_stock``.
    """

    PAGE = "page:home"

    @pytest.fixture
    def watched(self, settings, django_capture_on_commit_callbacks):
        """Run a restore; what it reindexed, marked stale and announced."""

        def run(restore):
            settings.DISABLE_CACHE = False
            cache.delete(data_purge.QUEUE.key)
            back_in_stock = mock.Mock()
            product_back_in_stock.connect(
                back_in_stock, weak=False, dispatch_uid="test-restore"
            )
            try:
                with (
                    override_settings(
                        MEILISEARCH={"OFFLINE": False, "ASYNC_INDEXING": True}
                    ),
                    mock.patch(
                        "meili.tasks.index_documents_task.apply_async"
                    ) as indexed,
                    mock.patch(
                        "core.cache.invalidation.mark_surface_stale"
                    ) as stale,
                    django_capture_on_commit_callbacks(execute=True),
                ):
                    restore()
            finally:
                product_back_in_stock.disconnect(dispatch_uid="test-restore")
            return SimpleNamespace(
                documents=[
                    pk
                    for call in indexed.call_args_list
                    for pk in call.kwargs["kwargs"]["pks"]
                ],
                stale={call.args[0] for call in stale.call_args_list},
                pages=sorted(cache.set_members(data_purge.QUEUE.key)),
                back_in_stock=back_in_stock,
            )

        return run

    def _on_a_page(self, product):

        BuilderReference.objects.create(
            kind=ReferenceKind.PRODUCT,
            target=str(product.pk),
            document=self.PAGE,
            node_path="/sections/products",
        )

    def _assert_reached(self, seen, product):

        translations = ProductTranslation.objects.filter(master=product)
        assert set(seen.documents) == set(
            translations.values_list("pk", flat=True)
        )
        assert all(t.meili_serialize()["in_stock"] for t in translations)
        assert seen.stale >= {
            "products",
            "sitemap_seo",
            "recommendations",
            "builder_documents",
        }
        assert seen.pages == [self.PAGE]
        seen.back_in_stock.assert_not_called()

    def test_a_sold_out_catalogue_product_comes_back_everywhere(self, watched):

        row = next(row for row in PRODUCTS if row.stock > 0)
        sold_out = ProductFactory(
            slug=row.slug, stock=0, active=True, num_images=0, num_reviews=0
        )
        self._on_a_page(sold_out)

        seen = watched(account_reset._restore_demo_stock)

        sold_out.refresh_from_db()
        assert sold_out.stock == row.stock
        self._assert_reached(seen, sold_out)

    @pytest.mark.usefixtures("demo_tenant")
    def test_a_product_a_wiped_guest_order_sold_out_comes_back_everywhere(
        self, watched
    ):

        product = TestGuestCheckoutsAreCleared._guest_order_holding_stock()[1]
        # The guest bought the last units.
        Product.objects.filter(pk=product.pk).update(stock=0)
        self._on_a_page(product)

        seen = watched(
            lambda: account_reset._wipe_guest_checkouts(before=timezone.now())
        )

        product.refresh_from_db()
        assert product.stock == 2
        self._assert_reached(seen, product)

    def test_a_product_already_in_line_is_left_alone(self, watched):

        row = next(row for row in PRODUCTS if row.stock > 0)
        ProductFactory(
            slug=row.slug, stock=row.stock, num_images=0, num_reviews=0
        )

        seen = watched(account_reset._restore_demo_stock)

        assert seen.documents == []
        assert seen.stale == set()
        assert seen.pages == []
