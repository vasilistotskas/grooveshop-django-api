"""No changelist may pay one query per row.

For every admin the project registers, the changelist is rendered with
2 rows and then with 6, and the two renders must run the same number of
queries. A per-row query - a translation, a foreign key, a count read
by a list column or an expandable section - shows up as the difference.

Rows come from the app's factory where it produces distinct rows, and
from ``BUILDERS`` where a factory reuses rows (``get_or_create`` on a
related object) or does not exist. ``EXEMPT`` names the few admins
whose rows cannot grow, with the reason; a new admin that is in
neither place fails ``test_every_first_party_admin_is_covered``.
"""

from __future__ import annotations

import importlib
import inspect
import itertools
import pkgutil
import uuid
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import factory
import pytest
from django.apps import apps
from django.conf import settings
from django.contrib import admin as django_admin
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from giftcard.factories import GiftCardPurchaseFactory
from giftcard.models import GiftCardWithdrawal
from loyalty.models import Referral, ReferralReward
from order.factories.order import OrderFactory
from order.models import (
    Invoice,
    OrderWithdrawal,
    RetailCredit,
    ReturnReceipt,
)
from order.models.retail_credit import CreditReason
from order.models.stock_log import StockLog
from page_config.models import (
    ContentPage,
    ContentPageTranslation,
    LegalDocumentVersion,
)
from product.factories.product import ProductFactory
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

FIRST_PARTY = {
    path.name
    for path in Path(settings.SRC_DIR).iterdir()
    if (path / "__init__.py").exists()
}

_sequence = itertools.count()


def _uid() -> str:
    return f"{next(_sequence)}-{uuid.uuid4().hex[:8]}"


def _first_choice(model_label: str, field: str):
    return apps.get_model(model_label)._meta.get_field(field).choices[0][0]


def _product():
    return ProductFactory()


def _user():
    return UserAccountFactory()


def _build_stock_log():
    StockLog.objects.create(
        product=_product(),
        operation_type=StockLog.OPERATION_INCREMENT,
        quantity_delta=1,
        stock_before=0,
        stock_after=1,
        reason="growth",
    )


def _build_legal_document_version():
    page = ContentPage.objects.create(
        slug=f"growth-{_uid()}", is_published=True
    )
    ContentPageTranslation.objects.create(
        master=page, language_code="el", title="Όροι", body="<p>κ</p>"
    )
    LegalDocumentVersion.objects.in_force(page.slug, "el")


def _build_retail_credit():
    order = OrderFactory(num_order_items=0)
    invoice = Invoice.objects.create(
        order=order, invoice_number=f"INV-{_uid()}"
    )
    return RetailCredit.objects.create(
        order=order,
        invoice=invoice,
        reason=CreditReason.SETTLEMENT,
        credit_number=f"CRD-{_uid()}",
    )


def _build_return_receipt():
    order = OrderFactory(num_order_items=0)
    invoice = Invoice.objects.create(
        order=order, invoice_number=f"INV-{_uid()}"
    )
    return ReturnReceipt.objects.create(
        order=order, invoice=invoice, return_number=f"RET-{_uid()}"
    )


def _referral():
    referral = Referral.objects.create(friend=_user(), referrer=_user())
    ReferralReward.objects.create(
        referral=referral, order=OrderFactory(num_order_items=0)
    )


def _withdrawal():
    order = OrderFactory(num_order_items=1)
    withdrawal = OrderWithdrawal.objects.create(
        order=order, full_name="Maria Papadopoulou", email=order.email
    )
    withdrawal.items.create(order_item=order.items.get(), quantity=1)
    return withdrawal


def _gift_card_withdrawal():
    purchase = GiftCardPurchaseFactory()
    return GiftCardWithdrawal.objects.create(
        purchase=purchase,
        full_name="Maria Papadopoulou",
        email=purchase.buyer_email,
        card_was_active=True,
        owed_at_submit=purchase.amount.amount,
    )


def _campaign():
    """A campaign on a topic of its own, so the topic column grows with it."""
    topic = __import__(
        "user.factories.subscription", fromlist=["SubscriptionTopicFactory"]
    ).SubscriptionTopicFactory(category="NEWSLETTER")
    return __import__(
        "newsletter.models", fromlist=["NewsletterCampaign"]
    ).NewsletterCampaign.objects.create(topic=topic, name=uuid.uuid4().hex)


BUILDERS: dict[str, Callable[[], object]] = {
    "order.OrderWithdrawal": _withdrawal,
    "giftcard.GiftCardWithdrawal": _gift_card_withdrawal,
    "newsletter.NewsletterCampaign": _campaign,
    "emails.EmailLog": lambda: __import__(
        "emails.models", fromlist=["EmailLog"]
    ).EmailLog.objects.create(
        type_key="order.shipped",
        status="sent",
        recipient_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        recipient_masked="a***@b***.test",
        subject="Your order has shipped",
    ),
    "emails.EmailSuppression": lambda: __import__(
        "emails.models", fromlist=["EmailSuppression"]
    ).EmailSuppression.objects.create(
        address_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        recipient_masked="a***@b***.test",
        reason="hard_bounce",
        scope="all",
    ),
    # Factories that reuse a related row, so their batches do not grow.
    # NEW: the changelist opens on the reviews waiting for approval, so
    # only those rows are rendered; the factory cycles through statuses.
    "product.ProductReview": lambda: __import__(
        "product.factories.review", fromlist=["ProductReviewFactory"]
    ).ProductReviewFactory(product=_product(), user=_user(), status="NEW"),
    "product.ProductFavourite": lambda: __import__(
        "product.factories.favourite", fromlist=["ProductFavouriteFactory"]
    ).ProductFavouriteFactory(product=_product(), user=_user()),
    "order.OrderItem": lambda: __import__(
        "order.factories.item", fromlist=["OrderItemFactory"]
    ).OrderItemFactory(
        order=__import__(
            "order.factories.order", fromlist=["OrderFactory"]
        ).OrderFactory(num_order_items=0),
        product=_product(),
    ),
    "cart.Cart": lambda: __import__(
        "cart.factories.cart", fromlist=["CartFactory"]
    ).CartFactory(user=_user()),
    "cart.CartItem": lambda: __import__(
        "cart.factories.item", fromlist=["CartItemFactory"]
    ).CartItemFactory(
        cart=__import__(
            "cart.factories.cart", fromlist=["CartFactory"]
        ).CartFactory(user=_user()),
        product=_product(),
    ),
    "blog.BlogAuthor": lambda: __import__(
        "blog.factories.author", fromlist=["BlogAuthorFactory"]
    ).BlogAuthorFactory(user=_user()),
    "notification.NotificationUser": lambda: __import__(
        "notification.factories.user", fromlist=["NotificationUserFactory"]
    ).NotificationUserFactory(
        user=_user(),
        notification=__import__(
            "notification.factories.notification",
            fromlist=["NotificationFactory"],
        ).NotificationFactory(),
    ),
    # Factories that get_or_create on a field; give each row its own.
    "user.UserAddress": lambda: __import__(
        "user.factories.address", fromlist=["UserAddressFactory"]
    ).UserAddressFactory(user=_user()),
    "loyalty.Referral": _referral,
    "loyalty.LoyaltyTier": lambda: __import__(
        "loyalty.factories.tier", fromlist=["LoyaltyTierFactory"]
    ).LoyaltyTierFactory(required_level=1000 + next(_sequence)),
    "vat.Vat": lambda: __import__(
        "vat.factories",
        fromlist=["VatFactory"],
        # One decimal place; a non-zero tenth never lands on a seeded rate.
    ).VatFactory(
        value=Decimal(f"{next(_sequence) % 99}.{next(_sequence) % 9 + 1}")
    ),
    # Models without a factory.
    "tenant.Tenant": lambda: store_tenant(f"growth_{_uid()}".replace("-", "_")),
    "tenant.TenantDomain": lambda: __import__(
        "tenant.models", fromlist=["TenantDomain"]
    ).TenantDomain.objects.create(
        domain=f"{_uid()}.example.org",
        tenant=store_tenant(f"growth_{_uid()}".replace("-", "_")),
    ),
    "tenant.UserTenantMembership": lambda: __import__(
        "tenant.models", fromlist=["UserTenantMembership"]
    ).UserTenantMembership.objects.create(
        user=_user(), tenant=store_tenant(f"growth_{_uid()}".replace("-", "_"))
    ),
    "tenant.TenantArchive": lambda: __import__(
        "tenant.models", fromlist=["TenantArchive"]
    ).TenantArchive.objects.create(
        schema_name=f"archived_{_uid()}".replace("-", "_"),
        tenant_name="Archived store",
        destroyed_at=timezone.now(),
    ),
    # A failed task row names its store in ``meta`` (core.result_backend),
    # so the Store column must resolve it without a query per row.
    "django_celery_results.TaskResult": lambda: __import__(
        "django_celery_results.models", fromlist=["TaskResult"]
    ).TaskResult.objects.create(
        task_id=_uid(),
        task_name="core.tasks.example",
        status="FAILURE",
        meta={"schema_name": "webside"},
    ),
    "django_celery_results.GroupResult": lambda: __import__(
        "django_celery_results.models", fromlist=["GroupResult"]
    ).GroupResult.objects.create(group_id=_uid(), result="[]"),
    "core.CachePurgeLog": lambda: __import__(
        "core.cache.models", fromlist=["CachePurgeLog"]
    ).CachePurgeLog.objects.create(),
    "auth.Group": lambda: __import__(
        "django.contrib.auth.models", fromlist=["Group"]
    ).Group.objects.create(name=f"group-{_uid()}"),
    "user.UserDataExport": lambda: __import__(
        "user.models", fromlist=["UserDataExport"]
    ).UserDataExport.objects.create(user=_user()),
    "recommendation.RecommendationCandidate": lambda: __import__(
        "recommendation.models", fromlist=["RecommendationCandidate"]
    ).RecommendationCandidate.objects.create(
        product=_product(),
        candidate=_product(),
        strategy=_first_choice(
            "recommendation.RecommendationCandidate", "strategy"
        ),
        score=1,
    ),
    "recommendation.RecommendationEvent": lambda: __import__(
        "recommendation.models", fromlist=["RecommendationEvent"]
    ).RecommendationEvent.objects.create(
        surface=_first_choice("recommendation.RecommendationEvent", "surface"),
        strategy=_first_choice(
            "recommendation.RecommendationEvent", "strategy"
        ),
        kind=_first_choice("recommendation.RecommendationEvent", "kind"),
        product=_product(),
        impression_id=uuid.uuid4(),
    ),
    "order.StockLog": _build_stock_log,
    "order.Invoice": lambda: __import__(
        "order.models.invoice", fromlist=["Invoice"]
    ).Invoice.objects.create(
        order=__import__(
            "order.factories.order", fromlist=["OrderFactory"]
        ).OrderFactory(num_order_items=0),
        invoice_number=f"INV-{_uid()}",
    ),
    "order.RetailCredit": _build_retail_credit,
    "order.ReturnReceipt": _build_return_receipt,
    "order.Expense": lambda: __import__(
        "order.factories.expense", fromlist=["ExpenseFactory"]
    ).ExpenseFactory(),
    "order.VivaWebhookEvent": lambda: __import__(
        "order.models", fromlist=["VivaWebhookEvent"]
    ).VivaWebhookEvent.objects.create(
        transaction_id=_uid(),
        event_type_id=_first_choice("order.VivaWebhookEvent", "event_type_id"),
    ),
    "promotion.PromotionRedemption": lambda: __import__(
        "promotion.models", fromlist=["PromotionRedemption"]
    ).PromotionRedemption.objects.create(
        promotion=__import__(
            "promotion.factories.promotion", fromlist=["PromotionFactory"]
        ).PromotionFactory(),
        amount=1,
    ),
    "giftcard.GiftCardTransaction": lambda: __import__(
        "giftcard.models", fromlist=["GiftCardTransaction"]
    ).GiftCardTransaction.objects.create(
        gift_card=__import__(
            "giftcard.factories", fromlist=["GiftCardFactory"]
        ).GiftCardFactory(),
        kind=_first_choice("giftcard.GiftCardTransaction", "kind"),
        amount=1,
    ),
    "page_config.LegalDocumentVersion": _build_legal_document_version,
    "page_config.ContentPage": lambda: __import__(
        "page_config.models", fromlist=["ContentPage"]
    ).ContentPage.objects.create(slug=f"growth-{_uid()}"),
    "shipping_acs.AcsCodPayout": lambda: __import__(
        "shipping_acs.models", fromlist=["AcsCodPayout"]
    ).AcsCodPayout.objects.create(voucher_no=_uid()),
    "shipping_acs.AcsApiCall": lambda: __import__(
        "shipping_acs.models", fromlist=["AcsApiCall"]
    ).AcsApiCall.objects.create(
        alias="ACS_Test", duration_ms=1, outcome="ok", voucher_no=_uid()
    ),
    "shipping_acs.AcsUnrecognisedVoucher": lambda: __import__(
        "shipping_acs.models", fromlist=["AcsUnrecognisedVoucher"]
    ).AcsUnrecognisedVoucher.objects.create(
        voucher_no=_uid()[:20],
        pickup_date=__import__("datetime").date.today(),
        first_seen_at=__import__(
            "django.utils.timezone", fromlist=["now"]
        ).now(),
        last_seen_at=__import__(
            "django.utils.timezone", fromlist=["now"]
        ).now(),
    ),
    # Ended holds: the database allows one in force at a time.
    "shipping_acs.AcsVoucherHold": lambda: __import__(
        "shipping_acs.models", fromlist=["AcsVoucherHold"]
    ).AcsVoucherHold.objects.create(
        started_at=timezone.now(),
        last_failure_at=timezone.now(),
        ended_at=timezone.now(),
    ),
    "shipping_acs.AcsPickupListRun": lambda: __import__(
        "shipping_acs.models", fromlist=["AcsPickupListRun"]
    ).AcsPickupListRun.objects.create(
        pickup_date=__import__("datetime").date.today(),
        started_at=__import__("django.utils.timezone", fromlist=["now"]).now(),
        outcome="issued",
    ),
    "meta_capi.MetaCapiEventLog": lambda: __import__(
        "meta_capi.models", fromlist=["MetaCapiEventLog"]
    ).MetaCapiEventLog.objects.create(event_name="Purchase", event_id=_uid()),
    "ga4_mp.Ga4MpEventLog": lambda: __import__(
        "ga4_mp.models", fromlist=["Ga4MpEventLog"]
    ).Ga4MpEventLog.objects.create(
        order=__import__(
            "order.factories.order", fromlist=["OrderFactory"]
        ).OrderFactory(num_order_items=0),
    ),
    "google_ads_dm.GoogleAdsDmEventLog": lambda: __import__(
        "google_ads_dm.models", fromlist=["GoogleAdsDmEventLog"]
    ).GoogleAdsDmEventLog.objects.create(
        order=__import__(
            "order.factories.order", fromlist=["OrderFactory"]
        ).OrderFactory(num_order_items=0),
    ),
    "agent.AgentOrderEvent": lambda: __import__(
        "agent.models", fromlist=["AgentOrderEvent"]
    ).AgentOrderEvent.objects.create(
        order=__import__(
            "order.factories.order", fromlist=["OrderFactory"]
        ).OrderFactory(num_order_items=0),
        event_type=_first_choice("agent.AgentOrderEvent", "event_type"),
    ),
    "agent.AgentChange": lambda: __import__(
        "agent.models", fromlist=["AgentChange"]
    ).AgentChange.objects.create(
        action="set_alert_level",
        tier="a",
        state="applied",
        staff_id=1,
        agent_client="Growth app",
        agent_client_id=_uid(),
    ),
    "product.CatalogueJob": lambda: __import__(
        "product.models", fromlist=["CatalogueJob"]
    ).CatalogueJob.objects.create(
        kind="EXPORT",
        file_format="CSV",
        language="el",
        with_cost_price=False,
        product_ids=[1, 2],
        requested_by_id=1,
    ),
    "extra_settings.Setting": lambda: __import__(
        "extra_settings.models", fromlist=["Setting"]
    ).Setting.objects.create(
        name=f"GROWTH_{_uid()}".replace("-", "_").upper(),
        value_type="string",
        value_string="x",
    ),
    "scheduler.PeriodicTask": lambda: __import__(
        "scheduler.models", fromlist=["PeriodicTask"]
    ).PeriodicTask.objects.create(name=f"growth-{_uid()}"),
}

EXEMPT: dict[str, str] = {
    "builder.BrandGuide": "one row per store, a database singleton",
    "order.InvoiceCounter": "one row per numbering series",
    "order.CreditCounter": "one row per numbering series",
    "order.ReturnCounter": "one row per numbering series",
    "recommendation.RecommendationSlot": "one row per surface, seeded",
    "emails.EmailSwitch": "a page of the registry's types, not a list of rows",
}


def _factories() -> dict[type, type]:
    found: dict[type, type] = {}
    for app in sorted(FIRST_PARTY):
        try:
            module = importlib.import_module(f"{app}.factories")
        except ModuleNotFoundError:
            continue
        modules = [module]
        if hasattr(module, "__path__"):
            modules += [
                importlib.import_module(f"{app}.factories.{info.name}")
                for info in pkgutil.iter_modules(module.__path__)
            ]
        for mod in modules:
            for _name, obj in inspect.getmembers(mod, inspect.isclass):
                if (
                    issubclass(obj, factory.django.DjangoModelFactory)
                    and obj._meta.model is not None
                ):
                    found.setdefault(obj._meta.model, obj)
    return found


FACTORIES = _factories()


def _registered() -> list:
    return [
        model
        for model, model_admin in django_admin.site._registry.items()
        if type(model_admin).__module__.split(".")[0] in FIRST_PARTY
    ]


def _builder(model) -> Callable[[], object] | None:
    label = model._meta.label
    if label in BUILDERS:
        return BUILDERS[label]
    if model in FACTORIES:
        return FACTORIES[model]
    return None


def test_every_first_party_admin_is_covered():
    missing = sorted(
        model._meta.label
        for model in _registered()
        if model._meta.label not in EXEMPT and _builder(model) is None
    )
    assert not missing, (
        "admins with no way to build rows - add a BUILDERS entry or an "
        f"EXEMPT reason: {missing}"
    )


@pytest.mark.parametrize(
    "model",
    [
        pytest.param(model, id=model._meta.label)
        for model in _registered()
        if model._meta.label not in EXEMPT
    ],
)
def test_the_changelist_costs_the_same_for_more_rows(model):
    build = _builder(model)
    assert build is not None
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    url = reverse(
        f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist"
    )

    def measure() -> int:
        # The first render re-fills whatever the new rows invalidated
        # (the sidebar's cached counts); only the second is measured.
        client.get(url)
        with CaptureQueriesContext(connection) as queries:
            assert client.get(url).status_code == 200
        return len(queries.captured_queries)

    for _ in range(2):
        build()
    before_rows = model._default_manager.count()
    few = measure()

    for _ in range(4):
        build()
    assert model._default_manager.count() >= before_rows + 4, (
        "the builder did not add rows; the comparison would prove nothing"
    )
    assert measure() == few
