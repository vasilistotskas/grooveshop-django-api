"""The emails about one order (to its customer, and the store staff's
alerts about it): their builders and their types, ``shipment_email`` for a
carrier's own among them.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from html import unescape
from typing import Any

from django.utils import formats, timezone
from django.utils.html import strip_tags
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from core import store_settings
from core.utils.i18n import get_order_language
from core.utils.sanitize import has_visible_content, resolve_relative_urls
from core.utils.tenant_urls import (
    get_tenant_base_url,
    get_tenant_frontend_url,
)
from emails.declare import customer_email, staff_email
from emails.gates import FeatureGate, StoreSwitchGate
from emails.recipients import Recipient, customer_of
from emails.types import EmailType, Kind, MarketingBasis, RenderEnv
from order import confirmation_documents
from order.emails.context import (
    REVIEW_FORM_FRAGMENT,
    REVIEW_INVITING_STATUSES,
    STATUS_EMAIL_KEYS,
    STRIP_ATTRIBUTE,
    OrderDispute,
    email_language,
    is_paid_online,
    is_sample,
    order_lines,
    withdrawal_and_seller,
)
from order.emails.previews import (
    ORDER_EMAIL_KEYS,
    PREVIEW_OBJECTS,
    sample_credit,
    sample_dispute,
    sample_invoice,
    sample_order,
    sample_refund,
    sample_withdrawal,
    shipment_of,
)
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import (
    CHARGED_PAYMENT_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.lifecycle.confirmation import payment_went_through
from order.models import (
    Order,
    OrderHistory,
    OrderWithdrawal,
    PaymentTransaction,
)
from order.payments.payment import payment_provider_label
from order.payments.payment_ledger import PaymentLedger
from pay_way.enum.settlement import PaySettlement
from pay_way.models import PayWay
from product.email_photos import email_photo_urls
from product.models import Product
from product.models.review import ProductReview
from recommendation.order_email import order_email_strip
from shipping.enum import ParcelOutcome
from shipping.followed_parcel import followed_parcel_outcome
from tenant import features
from tenant.credentials import tenant_site_name

logger = logging.getLogger(__name__)

TEMPLATE_DIR = "emails/order"


# Where a rich text breaks a line: a ``<br>`` and the end of each block
# the policy allows (``core.utils.sanitize``). The text part puts a line
# there, and keeps at most one blank line in a row.
_LINE_ENDS = re.compile(
    r"<(?:br|hr)\s*/?>"
    r"|</(?:p|div|li|h[1-6]|blockquote|pre|section|details|summary"
    r"|ul|ol|table|caption|tr)>",
    re.IGNORECASE,
)
_BLANK_RUNS = re.compile(r"\n{3,}")


def _pay_way_rich_text(pay_way: PayWay, field: str) -> tuple[str, str]:
    """A pay way's translated rich text *field* for an email, as
    ``(html, text)``.

    The fields a store authors on a pay way (``instructions``,
    ``confirmation_note``) come from the admin WYSIWYG editor, so they
    carry HTML (e.g. ``<div>…</div>``) and links kept as typed, a path
    among them: the HTML email renders *html* with ``|safe`` and its
    paths resolved against the store, since an email has no address of
    its own. The plain-text email needs the tags stripped and entities
    unescaped, otherwise the customer sees raw ``<div>`` markup, and a
    line for each line break and block, or "line one<br>line two" and
    two paragraphs run together into one word.

    A field the editor emptied (``<p>&nbsp;</p>``) shows nothing, so it
    is ``("", "")``: the email prints no empty card for it.
    """
    stored = pay_way.safe_translation_getter(field, any_language=True) or ""
    if not has_visible_content(stored):
        return "", ""
    html = resolve_relative_urls(stored, get_tenant_base_url())
    lines = unescape(strip_tags(_LINE_ENDS.sub("\n", html))).splitlines()
    text = "\n".join(line.strip() for line in lines)
    return html, _BLANK_RUNS.sub("\n\n", text).strip()


def _confirmation_context(order: Order, env: RenderEnv) -> dict[str, Any]:
    """The context shared by the two confirmation emails."""
    pay_way = order.pay_way

    payment_instructions = ""
    payment_instructions_text = ""
    # Instructions only where the shopper has to act to pay: a
    # transfer made off the platform, or BOX NOW's pay-on-the-go,
    # paid through the link the carrier sends before the locker
    # opens. Cash handed to the courier needs nothing from the
    # shopper (owner review 2026-10-16, webside order 413). The
    # "include the order number in the payment reference" line
    # belongs to the transfer alone: nobody writes a reference
    # for the others. All of it only while the shopper still
    # owes the payment: a transfer the store already marked
    # received gets neither, nor a promise of
    # a confirmation that has happened.
    settled = payment_went_through(order)
    settlement = PaySettlement(pay_way.settlement) if pay_way else None
    payment_reference_needed = (
        not settled and settlement == PaySettlement.OFFLINE_TRANSFER
    )
    if (
        pay_way
        and not settled
        and settlement
        in (PaySettlement.OFFLINE_TRANSFER, PaySettlement.CARRIER_TERMINAL)
    ):
        payment_instructions, payment_instructions_text = _pay_way_rich_text(
            pay_way, "instructions"
        )

    # The store's note after the order (``PayWay.confirmation_note``) is
    # not "how to pay": it goes out whatever the settlement and the
    # payment state, in the one confirmation email the shopper gets
    # (``send_order_confirmation_email`` sends either this or the
    # payment-confirmed one, once).
    confirmation_note, confirmation_note_text = (
        _pay_way_rich_text(pay_way, "confirmation_note")
        if pay_way
        else ("", "")
    )

    # Does a SECOND email actually follow this one? Only when
    # the shopper still owes us a payment we will confirm
    # ourselves — an online payment that has not completed, or a
    # bank transfer we mark as received. Money the carrier
    # collects at the door or at the locker is never confirmed
    # by us (COD sits PENDING until the courier pays out, ~4
    # days later), so promising a confirmation email there
    # promises something that never arrives.
    expects_payment_confirmation = bool(
        pay_way and not settled and not pay_way.is_collected_on_delivery
    )

    # Suggestions are an extra in this email, never a reason to
    # lose it: a failure building them is logged and the
    # confirmation goes out without the strip.
    try:
        suggestion_strip = order_email_strip(order, language=env.language)
    except Exception:
        logger.exception(
            "Order #%s confirmation: suggestions failed, sending without them",
            order.id,
            extra={"order_id": order.id},
        )
        suggestion_strip = None
    setattr(order, STRIP_ATTRIBUTE, suggestion_strip)

    return {
        **_contract_terms_context(order, env),
        "order_id": order.id,
        "order": order,
        "items": order_lines(order),
        "suggested_products": (
            suggestion_strip.items if suggestion_strip else []
        ),
        "pay_way": pay_way,
        "payment_instructions": payment_instructions,
        "payment_instructions_text": payment_instructions_text,
        "confirmation_note": confirmation_note,
        "confirmation_note_text": confirmation_note_text,
        "is_paid": is_paid_online(order),
        "settled": settled,
        "expects_payment_confirmation": expects_payment_confirmation,
        "collected_on_delivery": bool(
            pay_way and pay_way.is_collected_on_delivery
        ),
        "payment_reference_needed": payment_reference_needed,
    }


def _contract_terms_context(order: Order, env: RenderEnv) -> dict[str, Any]:
    """What the confirmation carries as the contract's durable record
    (art. 8(7) of Directive 2011/83/EU): the right of withdrawal, the legal
    guarantee and who the seller is. The model withdrawal form, the terms
    the order was placed under and the notice of the legal guarantee travel
    with it as PDFs (``order.confirmation_documents``).

    The period is the one the order recorded when it was placed
    (``Order.withdrawal_period_days``), the one the withdrawal function
    enforces; who pays the return is the store's ``RETURN_FEES`` now, which
    is when the shopper reads it, and says nothing when the store has not
    stated it.

    The body names only the documents the message carries (a PDF that
    could not be made is left out, ``order.confirmation_documents``);
    a preview, which carries none, shows the message as it is meant to
    go.
    """
    language = env.language
    attached = {attachment.filename for attachment in env.attachments}
    recorded = order.terms_version_id is not None
    return_fees = store_settings.store_setting("RETURN_FEES")
    return {
        "withdrawal_days": order.withdrawal_period_days,
        **withdrawal_and_seller(language),
        "form_attached": env.is_preview
        or confirmation_documents.withdrawal_form_filename(
            order, language=language
        )
        in attached,
        "terms_attached": (env.is_preview and recorded)
        or confirmation_documents.terms_filename(order, language=language)
        in attached,
        "notice_attached": env.is_preview
        or confirmation_documents.legal_guarantee_notice_filename(
            order, language=language
        )
        in attached,
        "store_pays_return": return_fees == "free",
        "customer_pays_return": return_fees == "customer",
    }


# ---------------------------------------------------------------------------
# Builders: ``build_context(obj, env)`` of each type
# ---------------------------------------------------------------------------

#: The first words of an email staff sent again (``RenderEnv.again``): what
#: of it is as it was, and what is as it is now.
_ORDER_AGAIN = _(
    "We are sending you this email again, in case it did not reach you the "
    "first time. It shows your order as it is today."
)
_CONFIRMATION_AGAIN = _(
    "We are sending you the confirmation of the order you placed on %(date)s "
    "again, in case it did not reach you the first time. The addresses and "
    "the payment are shown as they are today."
)
_REFUND_AGAIN = _(
    "We are sending you this email again, in case it did not reach you the "
    "first time. It is about the same refund, not a second one."
)
_DOCUMENT_AGAIN = _(
    "We are sending you this email again, in case it did not reach you the "
    "first time. The attached document is the one already issued, not a new "
    "one."
)


def _confirmation(order: Order, env: RenderEnv) -> dict[str, Any]:
    with email_language(order, env.language):
        placed = timezone.localtime(order.created_at)
        return {
            **_confirmation_context(order, env),
            "again": _CONFIRMATION_AGAIN
            % {"date": formats.date_format(placed, "SHORT_DATE_FORMAT")}
            if env.again
            else "",
        }


def unreviewed_products(order: Order) -> dict[int, Product]:
    """The distinct products of *order* its shopper may still be invited to
    review, by product id, in the order of its lines.

    Empty when the store has product reviews off, when it requires a
    purchase to review and the order has no account (a guest order can
    never count as a verified purchase: ``product.managers.review.
    purchase_items`` matches on the order's user, so the link would only
    lead to a refusal), and for a product the shopper has reviewed already
    (one review per product and account).
    """
    if not features.feature_on("product_reviews"):
        return {}
    if not order.user_id and store_settings.store_setting(
        "PRODUCT_REVIEWS_PURCHASE_REQUIRED"
    ):
        return {}
    products = {line.product_id: line.product for line in order_lines(order)}
    if order.user_id and not is_sample(order):
        reviewed = ProductReview.objects.filter(
            user_id=order.user_id, product_id__in=products
        ).values_list("product_id", flat=True)
        for product_id in reviewed:
            products.pop(product_id)
    return products


def _review_links(order: Order, language: str) -> list[dict[str, str | None]]:
    """One "write a review" link per product of *order* still to review
    (``unreviewed_products``), to the storefront page that opens the review
    form (``REVIEW_FORM_FRAGMENT``), with its thumbnail URL (or ``None``
    when the product has no main image). A sample order's products are
    unsaved stand-ins whose ids may belong to real products, so it shows
    no photos."""
    products = unreviewed_products(order)
    if not products:
        return []
    thumbnails = {} if is_sample(order) else email_photo_urls(products)
    return [
        {
            "name": product.safe_translation_getter("name", any_language=True)
            or product.slug,
            "url": (
                get_tenant_frontend_url(
                    product.storefront_path, language=language
                )
                + REVIEW_FORM_FRAGMENT
            ),
            "image_url": thumbnails.get(product_id),
        }
        for product_id, product in products.items()
    ]


#: What the customer of a returned order reads of a parcel that never reached
#: them, by what its courier says of it. Of any other order the text is the
#: status's own: a return the customer made, or one no courier spoke of.
_NOT_DELIVERED: dict[ParcelOutcome, StrOrPromise] = {
    **dict.fromkeys(
        (ParcelOutcome.COMING_BACK, ParcelOutcome.RETURNED),
        _(
            "Your parcel was not delivered, so it goes back to the store. If "
            "you still want what you ordered, please contact us."
        ),
    ),
    ParcelOutcome.UNCOLLECTED: _(
        "Your parcel was not collected in time. If you still want what you "
        "ordered, please contact us."
    ),
    ParcelOutcome.LOOKED_FOR: _(
        "The courier cannot find your parcel, so it was not delivered. If you "
        "still want what you ordered, please contact us."
    ),
}


def _not_delivered(order: Order, status: str) -> StrOrPromise:
    if (
        status != OrderStatus.RETURNED
        or is_sample(order)
        # Delivered once: what comes back now is the customer's own return.
        or OrderHistory.objects.deliveries().filter(order=order).exists()
    ):
        return ""
    outcome = followed_parcel_outcome(order)
    return "" if outcome is None else _NOT_DELIVERED.get(outcome, "")


def _reached_at(order: Order, status: str) -> datetime | None:
    """When *order* reached *status*, or ``None`` when that is not known (an
    order created already delivered). ``status_updated_at`` is of the status it
    has now: a delivered order moves on to completed by itself."""
    if order.status == status:
        return order.status_updated_at
    return (
        OrderHistory.objects.for_order(order)
        .status_changes()
        .filter(new_value__status=status)
        .order_by("-pk")
        .values_list("created_at", flat=True)
        .first()
    )


def _status_update(order: Order, env: RenderEnv, status: str) -> dict[str, Any]:
    with email_language(order, env.language):
        return {
            "again": _ORDER_AGAIN if env.again else "",
            "reached_at": _reached_at(order, status),
            "order_id": order.id,
            "order": order,
            "items": order_lines(order),
            "status": status,
            "status_display": OrderStatus(status).label,
            "not_delivered": _not_delivered(order, status),
            "review_links": (
                _review_links(order, env.language)
                if status in REVIEW_INVITING_STATUSES
                else []
            ),
        }


def _review_request(order: Order, env: RenderEnv) -> dict[str, Any]:
    with email_language(order, env.language):
        return {
            "order_id": order.id,
            "order": order,
            "review_links": _review_links(order, env.language),
            "preferences_url": get_tenant_frontend_url(
                "/account/subscriptions/", language=env.language
            ),
        }


def _order_shipped(order: Order, env: RenderEnv) -> dict[str, Any]:
    with email_language(order, env.language):
        return {
            "again": _ORDER_AGAIN if env.again else "",
            "order_id": order.id,
            "order": order,
            "tracking_number": order.tracking_number,
            "carrier": order.shipping_carrier,
        }


def _refund_confirmation(
    refund: PaymentTransaction, env: RenderEnv
) -> dict[str, Any]:
    """The email about ONE refund (a ``PaymentTransaction`` REFUND)."""
    order = refund.order
    with email_language(order, env.language):
        # What THIS refund paid back and what is still held, so a partial
        # refund does not read as the whole order refunded.
        currency = refund.amount.currency
        still_held = (
            Decimal(0)
            if is_sample(order)
            else (
                PaymentLedger.captured(order)
                - PaymentLedger.refunded(order)
                - PaymentLedger.charged_back(order)
            )
        )
        # What became of the money paid: the order's payment says it, except of
        # an order that nobody had paid, which keeps the status it waits in
        # (``PaymentLedger.refund_status``).
        told = PaymentStatus(order.payment_status or PaymentStatus.REFUNDED)
        if told not in CHARGED_PAYMENT_STATUSES:
            told = (
                PaymentStatus.PARTIALLY_REFUNDED
                if still_held > 0
                else PaymentStatus.REFUNDED
            )
        return {
            "again": _REFUND_AGAIN if env.again else "",
            "order_id": order.id,
            "order": order,
            "status": "REFUNDED",
            # A lazy label, resolved by the render under the email's own
            # language: ``get_FOO_display()`` would resolve it at once,
            # under whatever locale the worker last left active, and a
            # customer got the status word in the wrong language.
            "status_display": told.label,
            "items": order_lines(order),
            "refund_amount": refund.amount,
            "payment_remaining": (
                Money(still_held, currency) if still_held > 0 else None
            ),
        }


def _document_issued(
    document: Any, env: RenderEnv, *, is_credit: bool
) -> dict[str, Any]:
    """The email that carries a registered receipt (or credit) PDF."""
    order = document.order
    with email_language(order, env.language):
        return {
            "again": _DOCUMENT_AGAIN if env.again else "",
            "order_id": order.id,
            "order": order,
            "document_number": document.document_number,
            "issue_date": document.issue_date,
            "mydata_mark": document.mydata_mark,
            "is_credit": is_credit,
        }


def _new_order_alert(order: Order, env: RenderEnv) -> dict[str, Any]:
    with email_language(order, env.language):
        return {
            "order_id": order.id,
            "order": order,
            "items": order_lines(order),
            "pay_way": order.pay_way,
        }


def _withdrawal_statement(
    withdrawal: OrderWithdrawal, env: RenderEnv
) -> dict[str, Any]:
    """A withdrawal statement as it was sent: what the customer is
    acknowledged and the store is told."""
    order = withdrawal.order
    lines = (
        vars(withdrawal)["sample_lines"]
        if is_sample(order)
        else withdrawal.items.select_related("order_item")
    )
    with email_language(order, env.language):
        return {
            "order_id": order.id,
            "order": order,
            "withdrawal": withdrawal,
            "lines": lines,
            "submitted_at": withdrawal.submitted_at,
        }


def _dispute_notification(
    dispute: OrderDispute, env: RenderEnv, *, lost: bool
) -> dict[str, Any]:
    """The store's alert that a provider dispute opened, or (``lost``)
    closed against the store and was recorded as a chargeback."""
    order = dispute.order
    reason = (order.metadata or {}).get("dispute_reason", "")
    chargeback = (
        order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGEBACK,
            provider_reference=dispute.dispute_id,
        ).first()
        if lost and not is_sample(order)
        else None
    )
    provider_name = (
        payment_provider_label(dispute.provider_code) or dispute.provider_code
    )
    with email_language(order, env.language):
        return {
            "order_id": order.id,
            "order": order,
            "site": tenant_site_name(),
            "provider": provider_name,
            "dispute_id": dispute.dispute_id,
            "reason": reason,
            "chargeback": chargeback,
            "lost": lost,
            "provider_name": provider_name,
        }


# ---------------------------------------------------------------------------
# The types
# ---------------------------------------------------------------------------


def _customer_of_order(order: Order) -> list[Recipient]:
    return [customer_of(order)]


def _customer_of_related_order(obj: Any) -> list[Recipient]:
    """For an object that is about an order (a refund, a document, a
    shipment): the order's customer."""
    return [customer_of(obj.order)]


def _customer_email(
    key: str,
    *,
    templates: str,
    recipients: Callable[[Any], list[Recipient]] = _customer_of_order,
    required: bool = True,
    area: str = "orders",
    **fields: Any,
) -> EmailType:
    ORDER_EMAIL_KEYS.add(key)
    return customer_email(
        key,
        templates=f"{TEMPLATE_DIR}/{templates}",
        recipients=recipients,
        required=required,
        area=area,
        **fields,
    )


def _staff_email(key: str, *, templates: str, **fields: Any) -> EmailType:
    ORDER_EMAIL_KEYS.add(key)
    return staff_email(key, templates=f"{TEMPLATE_DIR}/{templates}", **fields)


def shipment_email(
    key: str,
    *,
    carrier: str,
    templates: str,
    build_context: Callable[[Any, RenderEnv], dict[str, Any]],
    sample: Callable[[Order], Any],
    **fields: Any,
) -> EmailType:
    """Declare a carrier's email to the customer about the shipment of
    their order, from the carrier app's own ``emails.py``.

    It is an order email like the ones above: its templates are in
    ``emails/order/``, its recipient is the order's customer, and the admin
    previews it from a chosen order, through *carrier*'s shipment of it
    (``shipment_for_order``). *build_context* runs in the email's language
    with the order's translated rows switched to it (``email_language``);
    *sample* is given the unsaved sample order and returns the unsaved
    shipment the preview renders.
    """
    PREVIEW_OBJECTS[key] = shipment_of(carrier)

    def build(shipment: Any, env: RenderEnv) -> dict[str, Any]:
        with email_language(shipment.order, env.language):
            return build_context(shipment, env)

    return _customer_email(
        key,
        templates=templates,
        build_context=build,
        sample=lambda env: sample(sample_order(env)),
        recipients=_customer_of_related_order,
        area="shipping",
        **fields,
    )


_cart = FeatureGate(feature="cart", label=_("Cart feature"))

_customer_email(
    "order.received",
    title=_("Order received"),
    description=_("Sent when an order is placed and its payment is still due."),
    templates="order_received",
    subject=gettext_noop("Order Received - #{order_id}"),
    build_context=_confirmation,
    sample=lambda env: sample_order(
        env, settlement=PaySettlement.OFFLINE_TRANSFER
    ),
    list_id="order_confirmation",
    gates=(_cart,),
)
_customer_email(
    "order.payment_confirmed",
    title=_("Payment confirmed"),
    description=_("Sent when an order is placed with its payment captured."),
    templates="order_payment_confirmed",
    subject=gettext_noop("Payment Confirmed - Order #{order_id}"),
    build_context=_confirmation,
    sample=lambda env: sample_order(
        env, payment_status=PaymentStatus.COMPLETED
    ),
    list_id="order_confirmation",
    gates=(_cart,),
)
_customer_email(
    "order.shipped",
    title=_("Order shipped"),
    description=_("Sent when the parcel is in transit, with its tracking."),
    templates="order_shipped",
    subject=gettext_noop("Your Order #{order_id} Has Shipped"),
    build_context=_order_shipped,
    sample=lambda env: sample_order(env, status=OrderStatus.SHIPPED),
    list_id="shipping_notification",
)

# Declared before the status emails that share ``order_refunded``: the admin
# preview of a template renders the first type that sends it.
_customer_email(
    "order.refunded",
    title=_("Refund processed"),
    description=_("Sent once for every refund paid back to the customer."),
    templates="order_refunded",
    subject=gettext_noop("Refund Processed - Order #{order_id}"),
    build_context=_refund_confirmation,
    sample=sample_refund,
    list_id="refund_confirmation",
    recipients=_customer_of_related_order,
)

_STATUS_SUBJECT = gettext_noop(
    "Order #{order_id} Status Update - {status_display}"
)


def _status_email(
    status: OrderStatus,
    *,
    title: Any,
    description: Any,
    templates: str,
    required: bool,
) -> None:
    _customer_email(
        STATUS_EMAIL_KEYS[status],
        title=title,
        description=description,
        templates=templates,
        subject=_STATUS_SUBJECT,
        build_context=lambda order, env: _status_update(order, env, status),
        sample=lambda env: sample_order(env, status=status),
        list_id="order_status",
        required=required,
    )


_status_email(
    OrderStatus.DELIVERED,
    title=_("Order delivered"),
    description=_("Sent when the carrier reports the parcel delivered."),
    templates="order_delivered",
    required=False,
)
_status_email(
    OrderStatus.COMPLETED,
    title=_("Order completed"),
    description=_("Sent when a delivered, paid order is completed."),
    templates="order_completed",
    required=False,
)
_status_email(
    OrderStatus.CANCELED,
    title=_("Order canceled"),
    description=_("Sent when an order is canceled."),
    templates="order_canceled",
    required=True,
)
_status_email(
    OrderStatus.RETURNED,
    title=_("Order returned"),
    description=_("Sent when an order is returned to the store."),
    templates="order_returned",
    required=True,
)
_status_email(
    OrderStatus.REFUNDED,
    title=_("Order marked refunded"),
    description=_("Sent when an order is closed as refunded."),
    templates="order_refunded",
    required=True,
)

_customer_email(
    "order.review_request",
    title=_("Review reminder"),
    description=_(
        "Sent once, a few days after an order was delivered, to ask for a "
        "review of the products the customer has not reviewed yet."
    ),
    templates="review_request",
    subject=gettext_noop("How are you finding your order #{order_id}?"),
    build_context=_review_request,
    sample=lambda env: sample_order(env, status=OrderStatus.DELIVERED),
    list_id="order_review_request",
    required=False,
    kind=Kind.MARKETING,
    basis=MarketingBasis.EXISTING_CUSTOMER,
    gates=(
        FeatureGate(
            feature="product_reviews", label=_("Product reviews feature")
        ),
    ),
)

_mydata = StoreSwitchGate(
    setting="MYDATA_ENABLED", label=_("Issuing receipts through myDATA")
)
_customer_email(
    "order.receipt_issued",
    title=_("Receipt issued"),
    description=_("Sent with the PDF of a registered retail receipt."),
    templates="retail_document_issued",
    subject=gettext_noop(
        "Receipt {document_number} for your order #{order_id}"
    ),
    build_context=lambda document, env: _document_issued(
        document, env, is_credit=False
    ),
    sample=sample_invoice,
    list_id="order_invoice",
    recipients=_customer_of_related_order,
    gates=(_mydata,),
)
_customer_email(
    "order.credit_issued",
    title=_("Credit receipt issued"),
    description=_("Sent with the PDF of a registered retail credit receipt."),
    templates="retail_document_issued",
    subject=gettext_noop(
        "Credit receipt {document_number} for your order #{order_id}"
    ),
    build_context=lambda document, env: _document_issued(
        document, env, is_credit=True
    ),
    sample=sample_credit,
    list_id="order_credit",
    recipients=_customer_of_related_order,
    gates=(_mydata,),
)

_customer_email(
    "order.withdrawal_received",
    title=_("Withdrawal received"),
    description=_(
        "The acknowledgement the law requires of a customer's withdrawal "
        "from an order: what they withdrew from and when."
    ),
    templates="withdrawal_received",
    subject=gettext_noop("We received your withdrawal - Order #{order_id}"),
    build_context=_withdrawal_statement,
    sample=sample_withdrawal,
    list_id="order_withdrawal",
    recipients=lambda withdrawal: [
        Recipient(
            address=withdrawal.email,
            language=get_order_language(withdrawal.order),
        )
    ],
)
_staff_email(
    "team.withdrawal_received",
    title=_("Withdrawal statement"),
    description=_("Tells the store's staff that a customer withdrew."),
    templates="withdrawal_alert",
    subject=gettext_noop("Withdrawal statement - Order #{order_id}"),
    build_context=_withdrawal_statement,
    sample=sample_withdrawal,
)
_staff_email(
    "team.new_order",
    title=_("New order alert"),
    description=_("Tells the store's staff that an order was placed."),
    templates="admin_new_order",
    subject=gettext_noop("New order — #{order_id}"),
    build_context=_new_order_alert,
    sample=sample_order,
)
_staff_email(
    "team.dispute_opened",
    title=_("Dispute opened"),
    description=_("Tells the store's staff that a payment was disputed."),
    templates="dispute_notification",
    subject=gettext_noop(
        "[{site}] {provider} dispute opened — Order #{order_id}"
    ),
    build_context=lambda dispute, env: _dispute_notification(
        dispute, env, lost=False
    ),
    sample=sample_dispute,
)
_staff_email(
    "team.dispute_lost",
    title=_("Dispute lost"),
    description=_("Tells the store's staff that a dispute closed against it."),
    templates="dispute_notification",
    subject=gettext_noop(
        "[{site}] {provider} dispute lost — Order #{order_id}"
    ),
    build_context=lambda dispute, env: _dispute_notification(
        dispute, env, lost=True
    ),
    sample=sample_dispute,
)
