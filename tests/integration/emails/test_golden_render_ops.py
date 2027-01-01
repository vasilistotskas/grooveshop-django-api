"""The operational alerts as the store's staff read them.

Like ``test_golden_render_domains``: each case runs the real code that sends
the alert over fixed rows and compares the message that reaches
``mail.outbox`` (subject, recipients, From, headers, HTML and text, in Greek
and English) with the files in ``golden/``. These mails had no template and
no translation before they became email types, so the files record what they
are now; a deliberate change re-records them in the same commit
(``tests/utils/golden.py``).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.utils import translation
from django.utils.translation import gettext, gettext_lazy
from djmoney.money import Money

from blog.emails import alert_post_title
from blog.factories.post import BlogPostFactory
from blog.models.comment import BlogComment
from blog.tasks import send_comment_pending_alert
from builder import scheduling
from builder.models import BuilderScheduledPublish
from builder.services import drafts
from builder.storefront import clear_catalogue_cache
from emails.send import send_email
from giftcard import disputes
from giftcard.emails import GiftCardReversal, GiftCardReversalReason
from giftcard.enum import GiftCardPurchaseStatus
from giftcard.factories import GiftCardPurchaseFactory
from loyalty.reversals import ReversedOrderPoints
from order.emails.ops import Overcharged, RefundFailed
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.factories.payment_transaction import PaymentTransactionFactory
from order.payments.payment_review import (
    PAYMENT_WITHOUT_ORDER_CLAIM_KEY,
    PaymentReviewService,
)
from product.emails import alert_product_name
from product.enum.review import ReviewStatus
from product.factories.product import ProductFactory
from product.factories.review import ProductReviewFactory
from product.tasks import send_review_pending_alert
from shipping.alerts import (
    alert_admins_shipment_creation_failed,
    alert_admins_webhook_processing_failed,
)
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.services.cod import AcsCod
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.unrecognised import AcsUnrecognisedVouchers
from shipping_acs.tasks.cod import alert_unremitted_cod_payouts
from shipping_acs.tasks.tracking import check_stale_acs_shipments
from tenant import features
from tenant.enum import TenantMembershipRole
from tests.utils.builder import FakeCatalogue, document, hero, reviewed_now
from tests.utils.golden import assert_golden, snapshot
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

GOLDEN = Path(__file__).parent / "golden"

STORE_INBOX = "owner@store.test"
NOW = datetime(2026, 3, 14, 10, 30, tzinfo=UTC)
PURCHASE_UUID = UUID("00000000-0000-4000-8000-0000000000e1")


@pytest.fixture(params=["el", "en"])
def language(request):
    return request.param


@pytest.fixture(autouse=True)
def _greek_catalogue_is_compiled():
    with translation.override("el"):
        assert gettext("Stale shipments digest") != "Stale shipments digest", (
            "run `uv run python manage.py compilemessages --ignore=.venv`"
        )


@pytest.fixture(autouse=True)
def _store(settings, language, open_email_gates):
    """A bound store in the language under test, fixed platform sender and
    hosts, every gate open, and a clock the parcel ages read."""
    settings.NUXT_BASE_URL = "https://shop.example"
    settings.API_BASE_URL = "https://api.shop.example"
    settings.DEFAULT_FROM_EMAIL = "noreply@platform.test"
    previous = bind_store_tenant(
        store_tenant(
            "acme",
            default_locale=language,
            store_name="Acme Gadgets",
            contact_email=STORE_INBOX,
            owner_email=STORE_INBOX,
        )
    )
    with (
        patch("shipping_acs.config.is_configured", return_value=True),
        patch("django.utils.timezone.now", return_value=NOW),
    ):
        yield
    unbind_store_tenant(previous)
    mail.outbox.clear()


def assert_sent(name: str, language: str) -> None:
    [message] = mail.outbox
    assert_golden(GOLDEN, name, language, snapshot(message))


class TestCarrierAlerts:
    def test_shipment_rejected(self, language):
        alert_admins_shipment_creation_failed(
            order_id=1234,
            carrier="ACS",
            error="ACS [ACS_Create_Voucher]: fill data error",
            remedy=gettext_lazy(
                "Fix the address on the order, then press “Issue ACS "
                "voucher now” on the order's ACS shipment."
            ),
        )

        assert_sent("ops_shipment_rejected", language)

    def test_webhook_failed(self, language):
        alert_admins_webhook_processing_failed(
            carrier="BoxNow",
            message_id="3f1c2a90-5b7e-4c1d-9d1e-0a6c1f2b7e11",
            error="KeyError: 'parcelId'",
        )

        assert_sent("ops_webhook_failed", language)


class TestAcsAlerts:
    def test_stale_shipments(self, language):
        AcsShipmentFactory(
            voucher_no="9700000001",
            order=OrderFactory(id=1201, num_order_items=0),
            shipment_state=AcsShipmentState.NEW,
            last_event_at=NOW - timedelta(days=5),
        )
        AcsShipmentFactory(
            voucher_no="9700000002",
            order=OrderFactory(id=1188, num_order_items=0),
            shipment_state=AcsShipmentState.IN_TRANSIT,
            last_event_at=NOW - timedelta(days=9),
        )
        mail.outbox.clear()

        assert check_stale_acs_shipments.run()["alerted"] == 2

        assert_sent("ops_stale_shipments", language)

    def test_unremitted_cod(self, language):
        for order_id, voucher, amount, days in (
            (1201, "9772892603", "24.48", 30),
            (1188, "9772892710", "61.00", 28),
        ):
            AcsShipmentFactory(
                order=OrderFactory(
                    id=order_id,
                    num_order_items=0,
                    status=OrderStatus.DELIVERED,
                    payment_status=PaymentStatus.PENDING,
                ),
                voucher_no=voucher,
                shipment_state=AcsShipmentState.DELIVERED,
                charge_type=AcsChargeType.COD,
                cod_amount=Money(Decimal(amount), "EUR"),
                delivery_date=NOW - timedelta(days=days),
            )
        mail.outbox.clear()

        assert alert_unremitted_cod_payouts.run()["alerted"] == 2

        assert_sent("ops_unremitted_cod", language)

    def test_unattributable_cod_payouts(self, language):
        AcsCod._alert_admins_unmatched_payouts(
            unmatched=2, skipped=1, cod_payment_date=date(2026, 3, 13)
        )

        assert_sent("ops_unattributable_cod_payouts", language)

    def test_voucher_request_unknown(self, language):
        AcsMintClaims._alert_voucher_request_unknown(
            1234,
            "ACS [ACS_Create_Voucher]: ACS timeout after 15s: Read timed out.",
        )

        assert_sent("ops_acs_voucher_request_unknown", language)

    def test_voucher_request_unknown_after_its_check_was_resolved(
        self, language
    ):
        AcsMintClaims._alert_voucher_request_unknown(
            1234,
            "ACS [ACS_Create_Voucher]: ACS timeout after 15s: Read timed out.",
            after_resolution=True,
        )

        assert_sent(
            "ops_acs_voucher_request_unknown_after_resolution", language
        )

    def test_unrecognised_vouchers(self, language):
        AcsUnrecognisedVouchers._raise_unrecognised_vouchers(
            ["7401573174", "7401573175"], date(2026, 3, 13)
        )

        assert_sent("ops_acs_unrecognised_vouchers", language)


class TestPaymentAlerts:
    def _canceled_order(self):
        return OrderFactory(
            id=1234,
            num_order_items=0,
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.CANCELED,
        )

    def test_payment_after_cancel(self, language):
        order = self._canceled_order()
        mail.outbox.clear()

        PaymentReviewService.record_payment_after_cancel(
            order, payment_id="pi_3QxExample", payment_method="stripe"
        )

        assert_sent("ops_payment_after_cancel", language)

    def test_payment_after_cancel_by_courier(self, language):
        """Cash a courier collected: the customer may have the goods."""
        order = self._canceled_order()
        PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.COD_COLLECTION,
            provider="acs_cod",
            provider_reference="9900000001",
        )
        mail.outbox.clear()

        PaymentReviewService.alert_payment_after_cancel(
            order.pk, payment_id="9900000001", payment_method="acs_cod"
        )

        assert_sent("ops_payment_after_cancel_by_courier", language)

    def test_payment_without_order(self, language):
        # The alert goes once per payment, and the cache outlives a test:
        # the recorded payment id is the same on every run.
        cache.delete(
            PAYMENT_WITHOUT_ORDER_CLAIM_KEY.format(payment_id="pi_3QxExample")
        )

        PaymentReviewService.alert_payment_without_order(
            "pi_3QxExample",
            captured=Money(Decimal("45.50"), "EUR"),
            task_id="golden-task",
        )

        assert_sent("ops_payment_without_order", language)

    def test_payment_mismatch(self, language):
        order = OrderFactory(
            id=1234,
            num_order_items=0,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        mail.outbox.clear()

        PaymentReviewService.flag_payment_mismatch(
            order,
            payment_id="pi_3QxExample",
            provider="Stripe",
            observed=Money(Decimal("40.00"), "EUR"),
            expected=Money(Decimal("45.50"), "EUR"),
        )

        assert_sent("ops_payment_mismatch", language)

    def test_overcharged(self, language):
        # ``Overcharge.sync_overcharge`` raises it; its own tests cover
        # when (``test_overcharge.py``).
        send_email(
            "ops.overcharged",
            Overcharged(
                order_id=1234,
                payment_id="pi_3QxExample",
                provider="stripe",
                excess=Money(Decimal("45.50"), "EUR"),
            ),
        )

        assert_sent("ops_overcharged", language)

    def test_overcharged_after_everything_had_gone_back(self, language):
        """A courier's cash: the customer may have kept the goods for it."""
        send_email(
            "ops.overcharged",
            Overcharged(
                order_id=1234,
                payment_id="9900000001",
                provider="acs_cod",
                excess=Money(Decimal("45.50"), "EUR"),
                given_back=Money(Decimal("45.50"), "EUR"),
            ),
        )

        assert_sent("ops_overcharged_given_back", language)

    def test_refund_failed(self, language):
        # The handler that raises it (``handle_stripe_refund_failed``) needs
        # a whole Stripe refund to run; its own tests cover that path.
        send_email(
            "ops.refund_failed",
            RefundFailed(
                order_id=1234,
                provider="Stripe",
                refund_id="re_3QxExample",
                amount=Money(Decimal("45.50"), "EUR"),
                reason="expired_or_canceled_card",
                points_taken_back=ReversedOrderPoints(),
            ),
        )

        assert_sent("ops_refund_failed", language)


class TestGiftCardAlerts:
    @pytest.fixture
    def purchase(self):
        return GiftCardPurchaseFactory(
            uuid=PURCHASE_UUID,
            buyer=UserAccountFactory(num_addresses=0),
            amount=Money(Decimal("50.00"), "EUR"),
            status=GiftCardPurchaseStatus.PAID,
        )

    def test_reversed_after_part_was_spent(self, language, purchase):
        mail.outbox.clear()

        send_email(
            "ops.gift_card_reversal",
            GiftCardReversal(
                purchase,
                GiftCardReversalReason.LOST,
                Decimal("20.00"),
                used=Decimal("20.00"),
            ),
        )

        assert_sent("ops_gift_card_reversed", language)

    def test_disputed(self, language, purchase):
        mail.outbox.clear()

        assert disputes.open_dispute(purchase, "dp_1")

        assert_sent("ops_gift_card_disputed", language)


class TestReviewAlert:
    def test_review_pending(self, language):
        product = ProductFactory(id=700_001, num_images=0, num_reviews=0)
        for code, name in (
            ("el", "Ασύρματα ακουστικά"),
            ("en", "Wireless earbuds"),
        ):
            product.set_current_language(code)
            product.name = name
            product.save()
        review = ProductReviewFactory(
            id=900_001,
            product=product,
            user=UserAccountFactory(
                num_addresses=0,
                first_name="Maria",
                last_name="Papadopoulou",
                username="maria",
            ),
            rate=8,
            status=ReviewStatus.NEW,
            translations=[],
        )
        for code in ("el", "en"):
            review.set_current_language(code)
            review.comment = "Great sound, the battery lasts all week."
        review.save()
        mail.outbox.clear()

        sent = send_review_pending_alert.run(
            review.pk, alert_product_name(product)
        )
        assert sent["status"] == "sent"

        assert_sent("ops_review_pending", language)


class TestCommentAlert:
    def test_comment_pending(self, language):
        post = BlogPostFactory(
            id=700_101,
            slug="choosing-headphones",
            num_tags=0,
            num_comments=0,
        )
        for code, title in (
            ("el", "Πώς διαλέγουμε ακουστικά"),
            ("en", "How to choose headphones"),
        ):
            post.set_current_language(code)
            post.title = title
            post.save()
        comment = BlogComment(
            id=900_101,
            post=post,
            user=UserAccountFactory(
                num_addresses=0,
                first_name="Maria",
                last_name="Papadopoulou",
                username="maria",
            ),
        )
        for code in ("el", "en"):
            comment.set_current_language(code)
            comment.content = "Thank you, this helped me decide."
        comment.save()
        mail.outbox.clear()

        sent = send_comment_pending_alert.run(
            comment.pk, alert_post_title(comment)
        )
        assert sent["status"] == "sent"

        assert_sent("ops_comment_pending", language)


class TestBuilderAlerts:
    def test_schedule_failed(self, language, settings):
        settings.NUXT_INTERNAL_BASE_URL = "http://storefront.test"
        clear_catalogue_cache()
        admin = store_staff(connection.tenant, role=TenantMembershipRole.ADMIN)
        product = ProductFactory(id=424242, active=True)
        with (
            patch(
                "builder.storefront.requests.get",
                side_effect=FakeCatalogue().get,
            ),
            patch.object(features, "feature_on", return_value=True),
        ):
            drafts.save_draft(
                admin,
                key="template:home",
                draft=document(("hero", hero("Spring", productId=product.pk))),
                i18n={},
                expected_revision=0,
            )
            schedule = scheduling.schedule_publish(
                admin,
                keys=["template:home"],
                reviewed=reviewed_now("template:home"),
                when=NOW + timedelta(hours=1),
                note="Spring sale",
            )
            product.delete()
            BuilderScheduledPublish.objects.filter(pk=schedule.pk).update(
                scheduled_for=NOW - timedelta(minutes=1)
            )
            mail.outbox.clear()

            # The storefront still answers: a block the pinned list lacks is
            # its to judge, and without an answer the schedule only waits.
            scheduling.run_due()
        clear_catalogue_cache()

        assert_sent("ops_builder_schedule_failed", language)
