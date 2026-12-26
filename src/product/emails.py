"""The product emails: their types, builders and samples.

The restock and price-drop alerts go to a customer who asked for them
(marketing: they can decline, and each carries the one-click unsubscribe);
a guest's alert is first confirmed from its own inbox (transactional: it
answers the request just made, see ``product.alerts``); the low-stock
alert goes to the store's own staff, and the notice that a catalogue file is
ready to the staff member who asked for it. ``emails.EmailsConfig``
imports this module at boot. What stays with the tasks
(``product.tasks``) is choosing WHEN to send: which alerts fired, the
claim on the products a low-stock run reports, and the bookkeeping after.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from djmoney.money import Money

from core.utils.i18n import store_language
from core.utils.tenant_urls import (
    get_tenant_api_base_url,
    get_tenant_frontend_url,
)
from emails.declare import (
    customer_email,
    marketing_email,
    staff_email,
    staff_member_email,
)
from emails.gates import FeatureGate
from emails.recipients import Recipient, customer_of
from emails.types import MarketingBasis, RenderEnv
from product.alerts import confirmation_url
from product.models import Product
from product.models.alert import ProductAlert
from product.models.catalogue_job import CatalogueJob
from product.models.review import ProductReview
from product.models.review_answer import ReviewAnswer
from tenant import features as tenant_features
from tenant.credentials import tenant_site_name
from user.models.account import UserAccount

TEMPLATE_DIR = "emails/product_alerts"

SAMPLE_PRODUCT_ID = 12345
SAMPLE_REVIEW_ID = 6789
SAMPLE_JOB_ID = 42

#: The account's own reviews with the store's answers: every review of the
#: customer is there, whatever became of its product.
ACCOUNT_REVIEWS_PATH = "/account/reviews"

#: How much of a review's comment the staff alert quotes; the admin page
#: has it all.
REVIEW_ALERT_COMMENT_CHARS = 300


@dataclass(frozen=True, slots=True)
class PriceDrop:
    """What a price-drop email is about: the alert, the price that reached
    its target, the old price it may name (``announced_prior_price``) and
    whether a promotion is in it."""

    alert: ProductAlert
    new_price: Decimal
    prior_price: Decimal | None
    offer: bool


@dataclass(frozen=True, slots=True)
class PendingReview:
    """What the pending-review alert is about: the review, and its product's
    name as it was queued. The subject carries the name, and a subject that
    changed between a send and its retry would be a second delivery."""

    review: ProductReview
    product_name: str


@dataclass(frozen=True, slots=True)
class LowStock:
    """What a low-stock email is about: the products it reports."""

    products: Sequence[Product]


def product_name_in(product: Product, language: str) -> str:
    """The product's name in *language*. parler fixes a model's language
    when it is loaded, so the language is stated here, whatever the task
    loaded the product in."""
    product.set_current_language(language)
    return (
        product.safe_translation_getter("name", any_language=True)
        or f"Product {product.slug or product.id}"
    )


def _alert_context(alert: ProductAlert, language: str) -> dict[str, Any]:
    product = alert.product
    name = product_name_in(product, language)
    return {
        "site": tenant_site_name(),
        "name": name,
        "product_name": name,
        "product_url": get_tenant_frontend_url(
            product.storefront_path, language=language
        ),
    }


def _restock(alert: ProductAlert, env: RenderEnv) -> dict[str, Any]:
    return _alert_context(alert, env.language)


def _price_drop(drop: PriceDrop, env: RenderEnv) -> dict[str, Any]:
    target = drop.alert.target_price
    assert target is not None  # ProductAlert.clean requires one for a drop
    currency = target.currency
    return {
        **_alert_context(drop.alert, env.language),
        "new_price": Money(drop.new_price, currency),
        "prior_price": (
            None
            if drop.prior_price is None
            else Money(drop.prior_price, currency)
        ),
        "per_unit": drop.alert.product.price_per_unit_at(
            drop.new_price, drop.prior_price
        ),
        "offer": drop.offer,
        "target_price": target,
    }


def _confirmation(alert: ProductAlert, env: RenderEnv) -> dict[str, Any]:
    return {
        **_alert_context(alert, env.language),
        "kind": alert.kind,
        "target_price": alert.target_price or "",
        "confirmation_url": confirmation_url(alert, language=env.language),
    }


def _low_stock(report: LowStock, env: RenderEnv) -> dict[str, Any]:
    rows = []
    for product in report.products:
        product.set_current_language(env.language)
        rows.append(
            {
                "name": product.safe_translation_getter(
                    "name", any_language=True
                )
                or f"Product #{product.id}",
                "sku": getattr(product, "sku", "") or "",
                "stock": product.stock,
                "low_stock_threshold": product.low_stock_threshold,
            }
        )
    return {
        "site": tenant_site_name(),
        "n": len(rows),
        "products": rows,
    }


def _recipient_of(alert: ProductAlert) -> list[Recipient]:
    """The alert's own address, else its account's, in the language the
    alert was made in; none when it has neither."""
    address = alert.email or (alert.user.email if alert.user_id else "")
    if not address:
        return []
    return [Recipient(address=address, language=alert.email_language)]


def _sample_product(env: RenderEnv, name: str, **fields: Any) -> Product:
    product = Product(id=SAMPLE_PRODUCT_ID, slug="sample-product", **fields)
    for code, _label in settings.LANGUAGES:
        product.set_current_language(code)
        product.name = name
    product.set_current_language(env.language)
    return product


def _sample_alert(env: RenderEnv, kind: str) -> ProductAlert:
    return ProductAlert(
        kind=kind,
        product=_sample_product(env, "Wireless headphones"),
        email=env.recipient.address,
        language_code=env.language,
        target_price=Money(Decimal("30.00"), "EUR"),
    )


def _sample_low_stock(env: RenderEnv) -> LowStock:
    return LowStock(
        products=[
            _sample_product(
                env,
                name,
                sku=sku,
                stock=stock,
                low_stock_threshold=5,
            )
            for name, sku, stock in (
                ("Wireless headphones", "SKU-100", 2),
                ("USB-C cable", "SKU-200", 0),
            )
        ]
    )


def alert_product_name(product: Product) -> str:
    """The name the staff alert carries, in the store's language."""
    return product.safe_translation_getter(
        "name", language_code=store_language(), any_language=True
    ) or str(product.pk)


def _review_pending(pending: PendingReview, env: RenderEnv) -> dict[str, Any]:
    review = pending.review
    # parler fixes a row's language when it is loaded: state it here.
    review.set_current_language(env.language)
    comment = review.safe_translation_getter("comment", any_language=True)
    return {
        "site": tenant_site_name(),
        "product_name": pending.product_name,
        "stars": review.stars,
        "reviewer": review.reviewer_label,
        "comment": Truncator(comment or "").chars(REVIEW_ALERT_COMMENT_CHARS),
        "admin_url": get_tenant_api_base_url()
        + reverse("admin:product_productreview_change", args=[review.pk]),
    }


def _sample_review(env: RenderEnv) -> PendingReview:
    review = ProductReview(
        id=SAMPLE_REVIEW_ID,
        product=_sample_product(env, "Wireless headphones"),
        user=UserAccount(first_name="Maria", last_name="Papadopoulou"),
        rate=8,
    )
    for code, _label in settings.LANGUAGES:
        review.set_current_language(code)
        review.comment = "Great sound, the battery lasts all week."
    review.set_current_language(env.language)
    return PendingReview(review, product_name="Wireless headphones")


def answered_review_path(review: ProductReview) -> str:
    """Where its customer reads the store's answer: their account's reviews,
    or the product's where the store has that page off."""
    if tenant_features.feature_on("account_reviews"):
        return ACCOUNT_REVIEWS_PATH
    return f"{review.product.storefront_path}#reviews"


def _review_answered(review: ProductReview, env: RenderEnv) -> dict[str, Any]:
    answer = review.answer
    return {
        "site": tenant_site_name(),
        "product_name": product_name_in(review.product, env.language),
        "answer": answer.text,
        # The store wrote it in one language, which may not be this mail's.
        "answer_language": answer.language_code,
        "answer_url": get_tenant_frontend_url(
            answered_review_path(review), language=env.language
        ),
    }


def _sample_answered_review(env: RenderEnv) -> ProductReview:
    review = _sample_review(env).review
    review.answer = ReviewAnswer(
        text="Thank you for your words. We are glad you enjoy it.",
        language_code=env.language,
    )
    return review


def _reviewer_of(review: ProductReview) -> list[Recipient]:
    """The customer who wrote *review*, in their account's language; none
    without an address."""
    return [customer_of(review.user)] if review.user.email else []


def _requester_of(job: CatalogueJob) -> list[Recipient]:
    """The staff member who asked for *job*, in the language they used; none
    when their account is gone or closed."""
    user = job.requested_by
    if not isinstance(user, UserAccount) or not (user.is_active and user.email):
        return []
    return [Recipient(address=user.email, language=job.language)]


def _catalogue_file(job: CatalogueJob, env: RenderEnv) -> dict[str, Any]:
    return {
        "site": tenant_site_name(),
        "products": job.done,
        "expires_at": job.expires_at,
        "admin_url": get_tenant_api_base_url()
        + reverse("admin:product_cataloguejob_change", args=[job.pk]),
    }


def _sample_catalogue_file(env: RenderEnv) -> CatalogueJob:
    return CatalogueJob(
        id=SAMPLE_JOB_ID,
        done=1250,
        language=env.language,
        expires_at=timezone.now() + timedelta(days=7),
    )


ALERTS_GATE = FeatureGate(
    feature="product_alerts", label=_("Product alerts feature")
)
REVIEWS_GATE = FeatureGate(
    feature="product_reviews", label=_("Product reviews feature")
)

marketing_email(
    "product.restock_alert",
    basis=MarketingBasis.CONSENT,
    title=_("Back in stock"),
    description=_(
        "Sent once to a customer who asked to hear when a product is "
        "available again."
    ),
    area="products",
    templates=f"{TEMPLATE_DIR}/restock_alert",
    subject=gettext_noop("[{site}] {name} is back in stock"),
    build_context=_restock,
    sample=lambda env: _sample_alert(env, "restock"),
    recipients=_recipient_of,
    list_id="product-restock-alerts",
    gates=(ALERTS_GATE,),
)
marketing_email(
    "product.price_drop_alert",
    basis=MarketingBasis.CONSENT,
    title=_("Price drop"),
    description=_(
        "Sent once to a customer who asked to hear when a product reaches "
        "their target price."
    ),
    area="products",
    templates=f"{TEMPLATE_DIR}/price_drop_alert",
    subject=gettext_noop("[{site}] {name} is now at your target price"),
    build_context=_price_drop,
    sample=lambda env: PriceDrop(
        alert=_sample_alert(env, "price_drop"),
        new_price=Decimal("25.50"),
        prior_price=Decimal("34.90"),
        offer=True,
    ),
    recipients=lambda drop: _recipient_of(drop.alert),
    list_id="product-price-drop-alerts",
    gates=(ALERTS_GATE,),
)

marketing_email(
    "product.review_answered",
    basis=MarketingBasis.CONSENT,
    title=_("Answer to a review"),
    description=_(
        "Sent once to a customer who asked, on their review, to be told when "
        "the store answers it."
    ),
    area="products",
    templates="emails/product/review_answered",
    subject=gettext_noop("[{site}] An answer to your review: {product_name}"),
    build_context=_review_answered,
    sample=_sample_answered_review,
    recipients=_reviewer_of,
    list_id="product-review-answers",
    gates=(REVIEWS_GATE,),
)

customer_email(
    "product.alert_confirmation",
    title=_("Product alert confirmation"),
    description=_(
        "Sent to the address a guest gave for a restock or price-drop "
        "alert, which starts only once the link in it is used (double "
        "opt-in)."
    ),
    area="products",
    templates=f"{TEMPLATE_DIR}/alert_confirmation",
    subject=gettext_noop("[{site}] Confirm your alert for {name}"),
    build_context=_confirmation,
    sample=lambda env: _sample_alert(env, "price_drop"),
    recipients=_recipient_of,
    gates=(ALERTS_GATE,),
)

staff_email(
    "team.low_stock",
    title=_("Low stock alert"),
    description=_(
        "Tells the store's staff which products have run down to their "
        "low-stock threshold."
    ),
    templates=f"{TEMPLATE_DIR}/low_stock_alert",
    subject=gettext_noop("[{site}] Low stock alert — {n} product(s)"),
    build_context=_low_stock,
    sample=_sample_low_stock,
    gates=(FeatureGate(feature="catalogue", label=_("Catalogue feature")),),
)

staff_member_email(
    "team.catalogue_file_ready",
    title=_("Catalogue file ready"),
    description=_(
        "Tells the staff member who exported the products that the file can "
        "be downloaded."
    ),
    templates="emails/team/catalogue_file_ready",
    subject=gettext_noop("[{site}] Your catalogue file is ready"),
    build_context=_catalogue_file,
    sample=_sample_catalogue_file,
    recipients=_requester_of,
)

staff_email(
    "ops.review_pending",
    area="ops",
    title=_("Review waiting for approval"),
    description=_(
        "Tells the store's staff that a customer's review waits for their "
        "approval before it shows to shoppers."
    ),
    templates="emails/product/review_pending",
    subject=gettext_noop(
        "[{site}] Review waiting for approval: {product_name}"
    ),
    build_context=_review_pending,
    sample=_sample_review,
    gates=(REVIEWS_GATE,),
)
