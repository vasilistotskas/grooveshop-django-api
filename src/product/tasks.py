import logging
from collections.abc import Callable
from decimal import Decimal

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import connection
from django.utils import timezone, translation
from djmoney.money import Money

from core import celery_app
from core.cache import invalidation
from core.db.locks import held_across_calls
from core.monitored_task import MonitoredTask
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
    SEARCH_TRANSIENT_ERRORS,
    TRANSIENT_ERRORS,
)
from core.utils.tenant_urls import storefront_path
from emails.send import Status, send_email, was_sent
from notification.enum import (
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationTypeEnum,
)
from notification.services import create_user_notification
from product import signals as product_signals
from product.alerts import (
    purge_unconfirmed_guest_alerts as _purge_unconfirmed_guest_alerts,
)
from product.alerts import request_guest_alert
from product.catalogue import imports as catalogue_imports
from product.catalogue import jobs as catalogue_jobs
from product.catalogue import purging
from product.emails import (
    ALERTS_GATE,
    LowStock,
    PendingReview,
    PriceDrop,
    alert_product_name,
    answered_review_path,
    product_name_in,
)
from product.enum.catalogue import CatalogueJobError, CatalogueJobStatus
from product.enum.review import ReviewStatus
from product.enum.search_text import SearchTextSource
from product.enum.stock import RESTOCK_STATES, StockState
from product.models.alert import ProductAlert, ProductAlertKind
from product.models.favourite import ProductFavourite
from product.models.product import Product
from product.models.review import ProductReview
from promotion import offer_sync
from tenant import features as tenant_features
from tenant.celery import (
    TenantTask,
    dispatch_on_commit,
    run_for_all_tenants,
)

logger = logging.getLogger(__name__)


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def notify_back_in_stock_favourites_live(product_id: int) -> dict:
    """Send an in-app live notification to users who favourited a product
    when its stock transitions from 0 back to positive.

    Complements the explicit ``send_product_alert_restock`` email task —
    that one emails ProductAlert RESTOCK subscribers (opt-in), this one
    fans out to the broader favouriters list (implicit interest). Users
    who are in both sets will see the live notification + receive the
    email; the two channels are intentionally independent.
    """
    if not tenant_features.feature_on("favourites"):
        return {"status": "skipped", "reason": "favourites_disabled"}

    try:
        product = Product.objects.get(id=product_id)
    except Product.DoesNotExist:
        logger.warning(
            "notify_back_in_stock_favourites_live: product %s not found",
            product_id,
        )
        return {"status": "skipped", "reason": "product_not_found"}

    product_link = storefront_path(product.storefront_path)
    product_name = (
        product.safe_translation_getter("name", any_language=True)
        or f"Product {product.slug or product.id}"
    )

    notified = 0
    favourites_qs = (
        ProductFavourite.objects.filter(product=product)
        .select_related("user")
        .iterator(chunk_size=500)
    )
    for favourite in favourites_qs:
        create_user_notification(
            favourite.user,
            kind=NotificationKindEnum.SUCCESS,
            category=NotificationCategoryEnum.PRODUCT,
            notification_type=NotificationTypeEnum.RESTOCK_FAVOURITE,
            link=product_link,
            # Plain text — the ``link`` field above carries the target
            # URL and the frontend wraps the whole card in a navigate
            # handler, so embedding ``<a>`` tags in the body would just
            # render as literal HTML in the bell and notifications
            # page (both use text interpolation, not v-html).
            translations={
                "en": {
                    "title": "Back in stock",
                    "message": f"{product_name} is available again.",
                },
                "el": {
                    "title": "Ξανά διαθέσιμο",
                    "message": f"Το {product_name} είναι ξανά διαθέσιμο.",
                },
            },
        )
        notified += 1

    logger.info(
        "notify_back_in_stock_favourites_live: notified %s users for product %s",
        notified,
        product_id,
    )
    return {
        "status": "success",
        "product_id": product_id,
        "notified": notified,
    }


def _shown(product: Product, price: Decimal, language: str) -> str:
    """A price of *product* as the emails of *language* print it
    (``37,20 €``), with its price per unit where it has one."""
    per_unit = product.price_per_unit_at(price)
    with translation.override(language):
        shown = str(Money(price, settings.DEFAULT_CURRENCY))
        return f"{shown} ({per_unit.text})" if per_unit else shown


def _said_of_price(
    product: Product, new_price: Decimal
) -> tuple[Decimal | None, bool]:
    """The old price a message about *new_price* may name, or ``None``, and
    whether a promotion is in *new_price*, which ends as the merchant's own
    price does not. Neither once the product has another price."""
    if product.effective_price != new_price:
        return None, False
    return (
        product.announced_prior_price,
        new_price < product.final_price.amount,
    )


_OFFER_EN = "The price includes an offer that runs now and can end."
_OFFER_EL = "Η τιμή περιλαμβάνει προσφορά που ισχύει τώρα και μπορεί να λήξει."


def _price_drop_texts(
    product: Product,
    name: str,
    new_price: Decimal,
    prior_price: Decimal | None,
    offer: bool,
) -> dict[str, dict[str, str]]:
    """The favourites notification in each language. It announces a reduction
    only with its prior price (Directive 98/6/EC, art. 6a); without one it
    names the new price alone. With *offer* it says the price can end."""
    offer_en = f"{_OFFER_EN} " if offer else ""
    offer_el = f"{_OFFER_EL} " if offer else ""
    new_en, new_el = (
        _shown(product, new_price, language) for language in ("en", "el")
    )
    if prior_price is None:
        return {
            "en": {
                "title": "New Price",
                "message": (
                    f"The price of {name} is now {new_en}. {offer_en}"
                    "Check it out now!"
                ),
            },
            "el": {
                "title": "Νέα Τιμή",
                "message": (
                    f"Η τιμή του {name} είναι τώρα {new_el}. {offer_el}"
                    "Δείτε το τώρα!"
                ),
            },
        }
    old_en, old_el = (
        _shown(product, prior_price, language) for language in ("en", "el")
    )
    return {
        "en": {
            "title": "Price Drop!",
            "message": (
                f"The price of {name} has dropped from {old_en} to {new_en}. "
                f"{offer_en}Check it out now!"
            ),
        },
        "el": {
            "title": "Μείωση Τιμής!",
            "message": (
                f"Η τιμή του {name} μειώθηκε από {old_el} σε {new_el}. "
                f"{offer_el}Δείτε το τώρα!"
            ),
        },
    }


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_price_drop_notifications(product_id: int, new_price: float) -> dict:
    """
    Notify users who favourited a product of its new, lower price.

    *new_price* is what a customer pays now, as the store shows it
    (``Product.effective_price``).

    Processes favourite users in batches via iterator() to avoid loading
    the full queryset into memory, and dispatches one notification per user.
    """
    if not tenant_features.feature_on("favourites"):
        return {"status": "skipped", "reason": "favourites_disabled"}

    try:
        product = Product.objects.get(id=product_id)
    except Product.DoesNotExist:
        logger.warning(
            "send_price_drop_notifications: product %s not found, skipping",
            product_id,
        )
        return {"status": "skipped", "reason": "product_not_found"}

    product_link = storefront_path(product.storefront_path)
    instance_name = (
        product.safe_translation_getter("name", any_language=True)
        or f"Product {product.slug or product.id}"
    )

    # Plain text — see restock task above for rationale.
    price = Decimal(str(new_price))
    texts = _price_drop_texts(
        product, instance_name, price, *_said_of_price(product, price)
    )

    notified = 0
    favourites_qs = (
        ProductFavourite.objects.filter(product=product)
        .select_related("user")
        .iterator(chunk_size=500)
    )

    for favourite in favourites_qs:
        create_user_notification(
            favourite.user,
            kind=NotificationKindEnum.INFO,
            category=NotificationCategoryEnum.PRODUCT,
            notification_type=NotificationTypeEnum.PRICE_DROP_FAVOURITE,
            link=product_link,
            translations=texts,
        )
        notified += 1

    logger.info(
        "Sent price-drop notifications for product %s to %s users",
        product_id,
        notified,
    )
    return {
        "status": "success",
        "product_id": product_id,
        "notified": notified,
    }


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
    soft_time_limit=600,
    time_limit=900,
)
def check_low_stock_products() -> dict:
    """Send a single consolidated low-stock alert to the admin.

    - Triggers per product only once: the run reads the products to alert,
      mails them and then flips `low_stock_alert_sent=True`, all under an
      advisory lock (``core.db.locks.held_across_calls``) so concurrent beat
      executions in HA setups do not both send. The flag is set only after
      the mail left: a flag set before it would lose the alert with a
      worker that is cancelled or killed mid-send; the lock goes with that
      worker's session and the next run alerts those products. Delivery is
      at-least-once: a worker killed after the mail left and before the flag
      repeats the alert.
    - Alerts on a product whose ``StockState`` is low or out of stock;
      clears the flag once it is back in stock.
    - Respects `low_stock_threshold=0` as "disabled for this product".
    """
    with held_across_calls(f"product.low_stock_alert:{connection.schema_name}"):
        # Auto-clear the flag on products back in stock. Runs on every
        # invocation regardless of whether an alert will be sent this time.
        Product.objects.by_stock_state(StockState.IN_STOCK).filter(
            low_stock_alert_sent=True
        ).update(low_stock_alert_sent=False)

        product_ids = list(
            Product.objects.by_stock_state(*RESTOCK_STATES)
            .filter(
                active=True,
                low_stock_alert_sent=False,
                low_stock_threshold__gt=0,
            )
            .values_list("id", flat=True)
        )
        if not product_ids:
            return {"alerted": 0}

        products_to_alert = list(
            Product.objects.filter(id__in=product_ids).prefetch_related(
                "translations"
            )
        )

        try:
            deliveries = send_email(
                "team.low_stock", LowStock(products_to_alert)
            )
        except Exception as e:
            logger.exception(
                "check_low_stock_products: failed to send alert email",
            )
            return {"alerted": 0, "error": str(e)}

        if not was_sent(deliveries):
            # Nobody to write to, the type switched off or its feature
            # closed: nothing is marked, so a run after that is fixed sends.
            reason = deliveries[0].status
            logger.warning(
                "check_low_stock_products: not sent (%s)",
                reason,
            )
            return {"alerted": 0, "reason": reason}

        Product.objects.filter(id__in=product_ids).update(
            low_stock_alert_sent=True
        )

    logger.info(
        "Low-stock alert email sent for %s product(s): %s",
        len(product_ids),
        product_ids,
    )
    return {"alerted": len(product_ids), "ids": product_ids}


def _notify_alerts(
    alerts, *, type_key: str, wrap=lambda alert: alert
) -> int | None:
    """Send the email of *type_key* for each alert still armed; returns how
    many were sent, or ``None`` when the type is off.

    An alert is single-shot: it is handled, sent or not, so a retry loop
    never hammers a broken address. Two runs can meet (two stock or price
    updates, each its own dispatch), so each alert is read, mailed and
    marked (``is_active`` off, ``notified_at`` set) under an advisory lock
    on it (``core.db.locks.held_across_calls``): the run that waits finds it
    marked. A mark set before the send would lose the mail with a worker
    that dies mid-send; the lock goes with that worker's session, and the
    copy delivered again sends the alert (under the same delivery id, so a
    mail that did leave is not sent twice). A type that is off (its feature
    closed, or the store switched it off) handles nothing and leaves every
    alert armed.
    """
    sent = 0
    for alert in alerts:
        with held_across_calls(
            f"product.alert:{connection.schema_name}:{alert.pk}"
        ):
            armed = ProductAlert.objects.filter(
                pk=alert.pk, is_active=True, notified_at__isnull=True
            )
            if not armed.exists():
                continue
            try:
                deliveries = send_email(type_key, wrap(alert))
            except Exception:
                logger.exception(
                    "Failed to send product alert %s (alert %s)",
                    type_key,
                    alert.pk,
                )
                armed.update(is_active=False, notified_at=timezone.now())
                continue
            if deliveries[0].status in (
                Status.SKIPPED_FEATURE_OFF,
                Status.SKIPPED_SWITCHED_OFF,
            ):
                return None
            armed.update(is_active=False, notified_at=timezone.now())
            sent += was_sent(deliveries)
    return sent


def _with_product(alerts, product):
    """The alerts, each pointing at the one product already loaded."""
    for alert in alerts:
        alert.product = product
        yield alert


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_product_alert_restock(product_id: int) -> dict:
    """Notify every active RESTOCK ProductAlert subscriber for a product."""
    if not ALERTS_GATE.is_open():
        return {"status": "skipped", "reason": "product_alerts_disabled"}

    try:
        product = Product.objects.get(id=product_id)
    except Product.DoesNotExist:
        return {"status": "skipped", "reason": "product_not_found"}

    alerts = ProductAlert.objects.filter(
        product_id=product_id,
        kind=ProductAlertKind.RESTOCK,
        is_active=True,
        notified_at__isnull=True,
    ).select_related("user")

    sent = _notify_alerts(
        _with_product(alerts, product), type_key="product.restock_alert"
    )
    if sent is None:
        return {"status": "skipped", "reason": "switched_off"}
    return {"status": "success", "product_id": product_id, "sent": sent}


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_product_alert_price_drop(product_id: int, new_price: float) -> dict:
    """Notify PRICE_DROP subscribers whose target_price is >= new_price,
    what a customer pays now (``Product.effective_price``)."""
    if not ALERTS_GATE.is_open():
        return {"status": "skipped", "reason": "product_alerts_disabled"}

    try:
        product = Product.objects.get(id=product_id)
    except Product.DoesNotExist:
        return {"status": "skipped", "reason": "product_not_found"}

    price = Decimal(str(new_price))
    prior_price, offer = _said_of_price(product, price)
    alerts = ProductAlert.objects.filter(
        product_id=product_id,
        kind=ProductAlertKind.PRICE_DROP,
        is_active=True,
        notified_at__isnull=True,
        target_price__gte=price,
        target_price_currency=getattr(settings, "DEFAULT_CURRENCY", "EUR"),
    ).select_related("user")

    sent = _notify_alerts(
        _with_product(alerts, product),
        type_key="product.price_drop_alert",
        wrap=lambda alert: PriceDrop(
            alert=alert, new_price=price, prior_price=prior_price, offer=offer
        ),
    )
    if sent is None:
        return {"status": "skipped", "reason": "switched_off"}
    return {"status": "success", "product_id": product_id, "sent": sent}


@celery_app.task(
    base=MonitoredTask,
    # The address the visitor typed is the payload; keep it out of the
    # failure log.
    sensitive_kwargs=frozenset({"email"}),
    # The visitor was answered 202 and nothing else asks for this again: a
    # store it could not enter is tried again (``TenantTask``).
    max_retries=3,
    default_retry_delay=60,
)
def request_guest_product_alert_task(
    *,
    product_id: int,
    kind: str,
    email: str,
    target_price: str | None,
    target_price_currency: str,
    language: str,
) -> dict:
    """Everything a guest's alert request does that depends on the address.

    ``ProductAlertViewSet.create`` only validates the request, then always
    enqueues this one task and answers 202, so neither its answer nor its
    cost tells a new address from a known one. Here: the row lookup,
    (re-)arming with the cooldown, the insert race, and queuing the
    confirmation email (which carries its own retry policy).
    """
    alert = request_guest_alert(
        product_id=product_id,
        kind=kind,
        email=email,
        target_price=Decimal(target_price) if target_price else None,
        target_price_currency=target_price_currency,
        language=language,
    )
    if alert is None:
        return {"status": "noop"}
    dispatch_on_commit(
        send_product_alert_confirmation, kwargs={"alert_id": alert.pk}
    )
    return {"status": "armed", "alert_id": alert.pk}


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_product_alert_confirmation(alert_id: int) -> dict:
    """Email the double opt-in link of a guest's pending alert. A no-op
    once the alert is confirmed or gone, so a retry is safe."""
    alert = (
        ProductAlert.objects.select_related("product")
        .filter(pk=alert_id)
        .first()
    )
    if alert is None or not alert.awaiting_confirmation:
        return {"status": "skipped", "reason": "not_pending"}
    if not was_sent(send_email("product.alert_confirmation", alert)):
        return {"status": "skipped", "reason": "not_sent"}
    return {"status": "sent", "alert_id": alert_id}


@celery_app.task(base=MonitoredTask)
def purge_unconfirmed_guest_alerts() -> dict:
    """Delete guest alerts never confirmed within their link's week.
    Registered as a periodic beat task, fanned out per tenant."""
    deleted = _purge_unconfirmed_guest_alerts()
    logger.info("purge_unconfirmed_guest_alerts: deleted %s row(s)", deleted)
    return {"status": "success", "deleted": deleted}


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=SEARCH_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def sync_price_records(product_ids: list[int]) -> dict[str, int]:
    """Re-record the consumer price of ``product_ids``, reindex them and
    purge their pages.

    Queued when something that is not a Product save moves what they show: a
    VAT rate changed or was deleted, or a migration corrected their earlier
    price (``product`` 0091), which leaves nothing to re-record.
    """
    documents = offer_sync.refresh_products(product_ids)
    invalidation.mark_surface_stale("products")
    return {"products": len(product_ids), "documents": documents}


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=SEARCH_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def reindex_products_for_search_text(source: str, pk: int) -> dict[str, int]:
    """Reindex the products whose search text includes the named row.

    A brand, category, attribute or attribute value renamed in the admin
    leaves its products' documents with the old text. A category can hold
    thousands of products, so finding them and queueing a document each
    happens here, never in the request that saved the rename.
    """
    lookup = SearchTextSource(source).product_lookup
    product_ids = list(
        Product.objects.filter(**{lookup: pk})
        .values_list("pk", flat=True)
        .distinct()
    )
    documents = product_signals.reindex_products_by_pk(product_ids)
    return {"products": len(product_ids), "documents": documents}


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=SEARCH_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def reevaluate_price_episodes() -> None:
    """Ask for every product's price records to be reconciled with its live
    price (``promotion.offer_sync.request_catalogue_run``).

    Every path that moves a price records it as it happens (see
    ``product.pricing.service``); this is the net under them. It picks up
    what none of them can see: the merchant's promotions toggle, a
    promotion that was running when this shipped, products saved by a
    release that predates the records. A product already in line costs
    one comparison and writes nothing.
    """
    offer_sync.request_catalogue_run()


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_review_pending_alert(
    review_id: int, product_name: str | None = None
) -> dict:
    """Email the store's operators that a review waits for approval.

    One mail per entry into ``NEW`` (see
    ``ProductReviewWriteSerializer.save``), as the ``ops.review_pending``
    email type, so the store's switch and recipients apply. A review that
    was moderated before this ran is skipped: there is nothing left to
    approve. The pipeline renders it in the store's own language, not the
    customer's, because staff read it. ``product_name`` is the subject's
    input, fixed when the alert was queued, so a retry is the same delivery
    and no inbox gets it twice; a message queued by the previous release
    carries none, since the broker outlives the rollout.
    """
    review = (
        ProductReview.objects.with_translations()
        .with_user()
        .with_product()
        .filter(pk=review_id, status=ReviewStatus.NEW)
        .first()
    )
    if review is None:
        return {"status": "skipped", "reason": "not_waiting"}

    sent = was_sent(
        send_email(
            "ops.review_pending",
            PendingReview(
                review, product_name or alert_product_name(review.product)
            ),
        )
    )
    return {"status": "sent" if sent else "skipped", "review_id": review.pk}


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_review_answer_notice(review_id: int) -> dict:
    """Tell a customer that the store answered their review: an in-app
    notification and the ``product.review_answered`` email, once per review.

    Only a customer who asked for it on the review (``notify_on_answer``),
    read here again: they can take it back, the store can remove the answer
    and the review can leave the public page between the answer and this
    run. The review is read, told and stamped (``answer_notified_at``) under
    an advisory lock, as the review reminder is, and stamped only after the
    email is settled: a copy of this task sends neither twice (the
    notification's ``dispatch_key``, the email's log row), and a mail server
    that is down leaves the retry something to do.
    """
    if not tenant_features.feature_on("product_reviews"):
        return {"status": "skipped", "reason": "product_reviews_disabled"}
    with held_across_calls(
        f"product.review_answered:{connection.schema_name}:{review_id}"
    ):
        review = (
            ProductReview.objects.for_list()
            .filter(
                pk=review_id,
                notify_on_answer=True,
                answer_notified_at__isnull=True,
                user__is_active=True,
            )
            .first()
        )
        if review is None or review.public_answer is None:
            return {"status": "skipped", "reason": "nothing_to_tell"}
        create_user_notification(
            review.user,
            kind=NotificationKindEnum.INFO,
            category=NotificationCategoryEnum.REVIEW,
            # No ``notification_type``: the storefront parses a closed list,
            # so a new one is added only once a storefront that takes it is
            # live (``api-contract/README.md``).
            link=storefront_path(answered_review_path(review)),
            distinct_by=f"review_answered:{review.pk}",
            translations=_review_answered_texts(review.product),
        )
        sent = was_sent(send_email("product.review_answered", review))
        # Not ``save``: shoppers see nothing of it, so nothing is purged.
        ProductReview.objects.filter(pk=review.pk).update(
            answer_notified_at=timezone.now()
        )
    return {"status": "sent" if sent else "told", "review_id": review_id}


def _review_answered_texts(product: Product) -> dict[str, dict[str, str]]:
    # Plain text, as every in-app notification.
    return {
        "en": {
            "title": "The store answered your review",
            "message": (
                f"Read the answer to your review of "
                f"{product_name_in(product, 'en')}."
            ),
        },
        "el": {
            "title": "Το κατάστημα απάντησε στην κριτική σας",
            "message": (
                f"Δείτε την απάντηση στην κριτική σας για το προϊόν "
                f"{product_name_in(product, 'el')}."
            ),
        },
    }


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def export_catalogue(self, job_id: int) -> dict:
    """Write the file of a catalogue export and email who asked for it.

    The file is written once: a run that finds it READY (the email's own
    retry, a redelivery) only sends the email, which carries the page's link
    and never the file.
    """
    job = catalogue_jobs.claim(job_id, retrying=self.request.retries > 0)
    if job is None:
        return {"status": "skipped", "job_id": job_id}
    if job.is_unfinished:
        try:
            job = catalogue_jobs.write_export(job)
        except catalogue_jobs.GivenUp:
            return {"status": "skipped", "job_id": job_id}
        except Exception:
            catalogue_jobs.fail(job_id)
            logger.exception("Catalogue export %s failed", job_id)
            raise
    send_email("team.catalogue_file_ready", job)
    return {"status": "success", "job_id": job_id, "products": job.done}


@celery_app.task(base=MonitoredTask)
def cleanup_catalogue_files() -> dict:
    """Delete the catalogue files past their expiry, exported and uploaded,
    and fail the exports whose worker died."""
    return {**catalogue_jobs.sweep(), "imports": purging.purge()}


def _import_step(
    job_id: int,
    step: Callable[[int], bool],
    *,
    goes_on_after: tuple[type[Exception], ...] = (),
) -> bool:
    """One step of an import. A failure that a retry can end, or one that the
    step *goes_on_after*, leaves the import at work; any other ends it."""
    try:
        return step(job_id)
    except (*TRANSIENT_ERRORS, *goes_on_after):
        raise
    except Exception:
        catalogue_imports.end(job_id, CatalogueJobError.UNEXPECTED)
        logger.exception("Catalogue import %s failed", job_id)
        raise


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def check_catalogue_import(job_id: int) -> dict:
    """Read an uploaded file and write what each row would change, or come
    back later while another file is read. No product is touched."""
    try:
        checked = _import_step(
            job_id,
            catalogue_imports.check,
            goes_on_after=(catalogue_imports.NotItsTurn,),
        )
    except catalogue_imports.NotItsTurn as later:
        dispatch_on_commit(
            check_catalogue_import,
            [job_id],
            countdown=later.again_after.total_seconds(),
        )
        checked = False
    return {"job_id": job_id, "checked": checked}


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def apply_catalogue_import(job_id: int) -> dict:
    """Apply the next rows of an import a person approved, or store its next
    pictures, then queue the rest."""
    try:
        more = _import_step(
            job_id,
            catalogue_imports.apply_chunk,
            # What was written stays, and ``resume_catalogue_imports`` queues
            # the rest. A check would start over and take as long again.
            goes_on_after=(
                SoftTimeLimitExceeded,
                catalogue_imports.NotItsTurn,
            ),
        )
    except catalogue_imports.NotItsTurn as later:
        dispatch_on_commit(
            apply_catalogue_import,
            [job_id],
            countdown=later.again_after.total_seconds(),
        )
        return {"job_id": job_id, "more": True}
    if more:
        dispatch_on_commit(apply_catalogue_import, [job_id])
    return {"job_id": job_id, "more": more}


@celery_app.task(base=MonitoredTask)
def resume_catalogue_imports() -> dict:
    """Queue again the imports whose task was lost."""
    found = catalogue_imports.stalled()
    for job_id, status in found:
        dispatch_on_commit(
            apply_catalogue_import
            if status == CatalogueJobStatus.APPLYING
            else check_catalogue_import,
            [job_id],
        )
    return {"resumed": len(found)}


# Suspended stores too: a file past its expiry holds a store's prices.
@celery_app.task(
    base=TenantTask, name="tenant.tasks.fanout_cleanup_catalogue_files"
)
def fanout_cleanup_catalogue_files():
    return run_for_all_tenants(
        "product.tasks.cleanup_catalogue_files", include_suspended=True
    )


@celery_app.task(
    base=TenantTask, name="tenant.tasks.fanout_resume_catalogue_imports"
)
def fanout_resume_catalogue_imports():
    return run_for_all_tenants("product.tasks.resume_catalogue_imports")
