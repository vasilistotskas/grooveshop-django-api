"""The nightly reset of the demo accounts.

``reset_demo_account`` removes everything a visitor can create while
signed in as a shared account and every guest checkout placed before the
run, then rebuilds the fixtures (``seeding.seed_demo_account``), puts the
catalogue's stock and price history back and returns the gift card to its
seeded balance. It runs only on a schema flagged ``is_demo``.
"""

from __future__ import annotations

from decimal import Decimal

from allauth.mfa.models import Authenticator
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone
from knox.models import AuthToken

from blog.models.comment import BlogComment
from builder import data_purge
from cart.models import Cart
from core.cache import invalidation
from devtools.demo_account.content import (
    B2B_EMAIL,
    GIFT_CARD_CODE,
    GIFT_CARD_SPENT,
    RETAIL_EMAIL,
)
from devtools.demo_account.seeding import seed_demo_account
from devtools.demo_catalogue import PRODUCTS
from devtools.demo_price_history import seed_price_history
from devtools.demo_store import common, purge
from devtools.demo_store.common import bump
from giftcard.enum import GiftCardStatus, GiftCardTransactionKind
from giftcard.models import GiftCard, GiftCardTransaction
from giftcard.services import GiftCardService
from loyalty.models.transaction import PointsTransaction
from notification.models import Notification, NotificationUser
from order.exceptions import StockReservationError
from order.inventory.reservations import StockReservations
from order.models.invoice import Invoice
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.retail_credit import RetailCredit
from order.models.return_receipt import ReturnReceipt
from order.models.stock_log import StockLog
from order.models.stock_reservation import StockReservation
from product import signals as product_signals
from product.models import Product
from product.models.review import ProductReview
from product.pricing.service import sync_product_prices
from promotion.models.redemption import PromotionRedemption

#: Everything a visitor can create while signed in as a shared account.
#: The nightly reset removes all of it before rebuilding the fixtures.
_VISITOR_OWNED = (
    "orders",
    "reviews",
    "blog comments",
    "carts",
    "points",
    "notifications",
    "sessions and tokens",
)


def _restore_gift_card() -> int:
    """Put the demo gift card back to its seeded balance and state.

    Guests on the demo store may spend it, and a redemption is a REDEEM
    row on an append-only ledger whose ``order`` goes ``SET_NULL`` when
    the reset deletes the guest's order — so without this the card only
    ever drains, and the next prospect is handed an empty card.

    Through the ledger, the way the domain corrects a balance (the
    admin's "Adjust balance" writes the same row): one ADJUST for the
    difference between the issued value and the RAW ledger sum — not
    ``GiftCard.balance``, which floors at zero and would leave the sum
    off after an over-drawn history. Nothing is overwritten, so the sum
    of the ledger is the balance again, and the card's history still
    shows every spend. The row is locked the way a redemption locks it
    (``plan_redemption(lock=True)``), so a checkout racing the reset
    cannot spend against the balance being restored.

    The state goes back to what ``GiftCardService.issue`` gave it:
    active, a fresh validity window, and no expiry reminder on record.
    A queryset ``update()``, like the rest of this reset, so no card
    save signal can fire. Neither ``GiftCard`` nor
    ``GiftCardTransaction`` has a save receiver today, and the reset
    must stay silent if one is added.

    Only the card the seed issued: ``GIFT_CARD_CODE`` is fixed and
    ``code`` is unique, while every other card carries a code
    ``generate_code`` drew.
    """
    with transaction.atomic():
        card = (
            GiftCard.objects.select_for_update()
            .filter(code=GIFT_CARD_CODE)
            .first()
        )
        if card is None:
            return 0
        ledger = card.transactions.aggregate(total=Sum("amount"))[
            "total"
        ] or Decimal(0)
        # The value it was ISSUED with, not today's constant (a card
        # holding more than its ``initial_value`` reads as a bug), less
        # what the seeded order spent of it.
        difference = (
            Decimal(card.initial_value.amount) - GIFT_CARD_SPENT - ledger
        )
        if difference:
            GiftCardTransaction.objects.create(
                gift_card=card,
                kind=GiftCardTransactionKind.ADJUST,
                amount=difference,
                description="Demo reset: balance restored",
            )
        GiftCard.objects.filter(pk=card.pk).update(
            status=GiftCardStatus.ACTIVE,
            expires_at=GiftCardService.default_expiry(),
            expiry_reminder_sent_at=None,
        )
    return int(bool(difference))


def reset_demo_account() -> dict[str, int]:
    """Put both accounts back the way the seed left them.

    Everything a visitor can create while signed in is removed first —
    see ``_VISITOR_OWNED`` — and so is every guest checkout placed before
    this run (``_wipe_guest_checkouts``); then the fixtures are rebuilt,
    the catalogue's stock is put back and the demo gift card is
    returned to its seeded balance (``_restore_gift_card``).
    Refuses to run on a schema that is not flagged ``is_demo``. The
    password is restored too: the adapter refuses a change through the
    API, but a reset that could not restore it would be one bug away
    from a store nobody can sign into.
    """
    # The wipe below deletes customer orders. The fanout only ever sends
    # ``is_demo`` schemas here (``src/tenant/tasks.py``), but a reset that
    # ran against a real merchant — a hand-run task, a wrong schema —
    # would delete that merchant's guest checkouts, so the store is
    # checked again at the point of deletion.
    if not common.current_tenant_is_demo():
        return {"skipped_not_a_demo_tenant": 1}

    # Everything a visitor placed BEFORE this run; nothing that lands
    # while the reset is working.
    started_at = timezone.now()
    report: dict[str, int] = {}
    user_model = get_user_model()
    emails = (RETAIL_EMAIL, B2B_EMAIL)

    for email in emails:
        user = user_model.objects.filter(email=email).first()
        if user is None:
            continue
        bump(report, "wiped", _wipe_visitor_data(user))

    for key, value in _wipe_guest_checkouts(before=started_at).items():
        bump(report, key, value)

    seeded = seed_demo_account()
    for key, value in seeded.items():
        report[f"seeded_{key}"] = value
    bump(report, "stock_restored", _restore_demo_stock())
    bump(report, "gift_card_restored", _restore_gift_card())
    for key, value in _restore_price_history().items():
        report[f"price_history_{key}"] = value
    return report


def _restore_price_history() -> dict[str, int]:
    """Keep the demo's markdowns announced.

    Without a full-price spell older than the Omnibus look-back window a
    reduction may not be shown, and the demo then has no product on
    offer. Its catalogue is seeded already marked down, so the history
    comes from ``demo_price_history``. Until 2026-10-16 that ran only as
    a ``seed_demo_store`` step, which production's demo never got: all
    12 markdowns were unannounced. The step leaves a correct history
    alone, so it is safe every night and repairs one that a price change
    has broken. A rebuild changes what product pages show, hence the
    purge.
    """
    report = seed_price_history()
    if report.get("rebuilt"):
        for key, value in purge.purge_caches().items():
            report[f"purged_{key}"] = value
    return report


def _wipe_guest_checkouts(*, before) -> dict[str, int]:
    """Remove the guest checkouts visitors placed on the demo store.

    A demo store invites strangers to walk the checkout, and a guest
    order is not under either shared account, so the account wipe never
    reached it — prod demo order #1 (2026-09-22) sat PENDING for good,
    because the demo store has no carrier to advance it and the
    auto-cancel only closes online payments.

    Not through ``OrderCancellation.cancel_order``: that is a customer-facing
    cancellation — it emails the guest "your order was canceled",
    cascades to the carrier and pushes the change to the agent gateway —
    for an order that is about to stop existing. What a cancel must
    ALSO do is kept: open reservations are released
    (``StockReservations.release_reservation``) and the stock the order
    physically took — its net DECREMENT / INCREMENT in ``StockLog``, the
    sum ``cancel_order`` restores — goes back, so a product outside the
    seeded catalogue does not drain either (``_restore_demo_stock``
    resets only the catalogue's quantities).

    The stock goes back with a queryset ``update()`` plus the INCREMENT
    ``StockLog`` row ``StockManager.increment_stock`` would write — not
    through ``increment_stock`` itself. That method saves the product,
    and the product's history signal (``src/product/signals.py``) turns a
    0 → positive stock into ``product_back_in_stock``, which emails every
    restock subscriber and pushes a live notification to favouriters;
    the save also queues a recommendation recompute. A reset that must
    be silent cannot go through it — ``_restore_demo_stock`` uses
    ``update()`` for the same reason. What the save would have done for
    the storefront is done by ``_refresh_restocked``.

    Then the rows go with ``hard_delete``: items, history and carrier
    shipments cascade; the audit trails that ``SET_NULL`` (stock log,
    webhook and analytics events) keep their rows. Coupon redemptions
    are deleted so the demo coupons' usage limits refill, and an invoice
    is removed first because ``Invoice.order`` is ``PROTECT``.
    """
    guests = Order.objects.all_with_deleted().filter(
        user__isnull=True, created_at__lt=before
    )
    orders = list(guests.values_list("id", "metadata"))
    if not orders:
        return {}
    order_ids = [order_id for order_id, _metadata in orders]

    reservation_ids = set(
        StockReservation.objects.filter(
            order_id__in=order_ids, consumed=False
        ).values_list("id", flat=True)
    )
    for _order_id, metadata in orders:
        reservation_ids.update(
            (metadata or {}).get("stock_reservation_ids") or []
        )
    for reservation_id in sorted(reservation_ids):
        try:
            StockReservations.release_reservation(reservation_id)
        except StockReservationError:
            # Already consumed or expired-and-cleaned: nothing held.
            continue

    restored = 0
    restocked: set[int] = set()
    taken = (
        StockLog.objects.filter(
            order_id__in=order_ids,
            operation_type__in=(
                StockLog.OPERATION_DECREMENT,
                StockLog.OPERATION_INCREMENT,
            ),
        )
        .values("order_id", "product_id")
        .annotate(net=Sum("quantity_delta"))
    )
    for row in taken:
        quantity = -row["net"]
        if quantity <= 0:
            continue
        with transaction.atomic():
            before_stock = (
                Product.objects.select_for_update()
                .values_list("stock", flat=True)
                .get(pk=row["product_id"])
            )
            Product.objects.filter(pk=row["product_id"]).update(
                stock=F("stock") + quantity
            )
            StockLog.objects.create(
                product_id=row["product_id"],
                order_id=row["order_id"],
                operation_type=StockLog.OPERATION_INCREMENT,
                quantity_delta=quantity,
                stock_before=before_stock,
                stock_after=before_stock + quantity,
                reason=f"Demo reset: guest order {row['order_id']} cleared",
            )
        restored += quantity
        restocked.add(row["product_id"])
    _refresh_restocked(restocked)

    PromotionRedemption.objects.filter(order_id__in=order_ids).delete()
    _delete_invoices(order_ids)
    _delete_payment_ledgers(order_ids)
    guests.hard_delete()
    return {"guest_orders": len(order_ids), "guest_stock_restored": restored}


def _delete_payment_ledgers(order_ids) -> int:
    """Remove the payment ledgers of these orders.

    ``PaymentTransaction.order`` is ``PROTECT``: a financial record
    outlives its order unless somebody removes it on purpose, and a reset
    that hard-deletes orders is that somebody. Demo checkouts are cash on
    delivery today, so this is normally empty, but a demo order that ever
    took a provider payment must not abort the nightly reset.
    """
    return PaymentTransaction.objects.filter(order_id__in=order_ids).delete()[0]


def _delete_invoices(order_ids) -> int:
    """Remove the receipts of these orders and their credit documents,
    rows AND their PDFs.

    A demo store issues no receipts, but its orders can still carry some:
    the fixtures used to seed them, and nothing stops an operator from
    issuing one. ``Invoice.order`` is ``PROTECT``, so they have to go
    before the orders do, and deleting the row alone would leave the PDF
    orphaned in the tenant's private storage.

    A refunded receipt also carries a credit document, and
    ``RetailCredit`` is ``PROTECT`` towards its order, its receipt and its
    refund ledger, so the credits go first of all. Prod demo CRD-2026-
    000001..3 aborted every nightly reset from 2026-10-14 on. So is
    ``ReturnReceipt`` towards the order and the receipt; it has no PDF.
    """
    documents = [
        *RetailCredit.objects.filter(order_id__in=order_ids),
        *Invoice.objects.filter(order_id__in=order_ids),
    ]
    for document in documents:
        if document.has_document():
            document.document_file.delete(save=False)
    RetailCredit.objects.filter(order_id__in=order_ids).delete()
    ReturnReceipt.objects.filter(order_id__in=order_ids).delete()
    Invoice.objects.filter(order_id__in=order_ids).delete()
    return len(documents)


def _wipe_visitor_data(user) -> int:
    """Delete what a visitor could have created under this account."""
    removed = 0
    orders = Order.objects.all_with_deleted().filter(user=user)
    # Rows that point at the orders go first. Invoices are ``PROTECT``;
    # redemptions would only be orphaned (``SET_NULL``) and keep counting
    # against a coupon's usage limit for ever.
    removed += PromotionRedemption.objects.filter(user=user).delete()[0]
    order_ids = list(orders.values_list("pk", flat=True))
    removed += _delete_invoices(order_ids)
    removed += _delete_payment_ledgers(order_ids)
    # Orders next: points transactions reference them. ``hard_delete``
    # over ``all_with_deleted``: ``Order``'s queryset ``delete()`` only
    # soft-deletes, so every reset left the previous night's four
    # fixtures behind as hidden rows (production demo schema: 12 of 17
    # orders on 2026-09-25).
    removed += orders.hard_delete()[0]
    removed += PointsTransaction.objects.filter(user=user).delete()[0]
    removed += ProductReview.objects.filter(user=user).delete()[0]
    removed += BlogComment.objects.filter(user=user).delete()[0]
    removed += Cart.objects.filter(user=user).delete()[0]
    # A notification addressed to this account alone goes with it; one
    # also delivered to other people is theirs too and stays.
    notification_ids = list(
        NotificationUser.objects.filter(user=user).values_list(
            "notification_id", flat=True
        )
    )
    removed += NotificationUser.objects.filter(user=user).delete()[0]
    removed += (
        Notification.objects.filter(pk__in=notification_ids)
        .exclude(notification_users__isnull=False)
        .delete()[0]
    )
    # A second factor enrolled by a visitor would lock everyone out. The
    # middleware refuses enrolment, so this is the belt to that brace.
    removed += Authenticator.objects.filter(user=user).delete()[0]
    removed += AuthToken.objects.filter(user=user).delete()[0]
    return removed


def _restore_demo_stock() -> int:
    """Put every demo product's stock back to its seeded quantity.

    A cash-on-delivery checkout consumes stock, so a demo left running
    drifts towards "out of stock" on exactly the products a prospect is
    most likely to try. ``update()``, not a save, for the reason
    ``_wipe_guest_checkouts`` gives; ``_refresh_restocked`` then does
    what the save would have done for the storefront.
    """
    restocked: list[int] = []
    for row in PRODUCTS:
        changed = list(
            Product.objects.filter(slug=row.slug)
            .exclude(stock=row.stock)
            .values_list("pk", flat=True)
        )
        if changed:
            Product.objects.filter(pk__in=changed).update(stock=row.stock)
            restocked += changed
    _refresh_restocked(restocked)
    return len(restocked)


def _refresh_restocked(product_ids) -> None:
    """What a save of these products' stock does for the storefront, for
    stock the reset wrote with ``update()``, which sends no ``post_save``.

    The price records learn which of them can be bought again.
    Their search documents are rebuilt (they hold ``stock`` and
    ``in_stock``, so a product sold out and put back stayed filtered out
    of in-stock listings until the 02:00 sync, ~22 hours later), every
    surface that declares ``product.Product`` is purged, and so are the
    page builder's documents that show them. Nothing else a save runs:
    no ``product_back_in_stock`` and no recommendation recompute.
    """
    ids = sorted(set(product_ids))
    if not ids:
        return
    sync_product_prices(ids)
    product_signals.reindex_products_by_pk(ids)
    for code in invalidation.surfaces_invalidated_by(Product):
        invalidation.mark_surface_stale(code)
    data_purge.record_products(ids)
