from __future__ import annotations

from typing import Self

from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import (
    BooleanField,
    Case,
    Count,
    DecimalField,
    ExpressionWrapper,
    F,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.expressions import Combinable
from django.db.models.functions import Cast, Coalesce, Concat, Least
from djmoney.models.fields import MoneyField

from core.managers import OptimizedManager, OptimizedQuerySet
from order.checkout.attribution import NEWSLETTER_MEDIUM, NEWSLETTER_SOURCE
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.receipt import ReceiptFlag
from order.enum.status import (
    ORDER_STATUSES_SHIPPING_NOTHING,
    PAYMENT_STATUSES_KEEPING_NOTHING,
    SETTLED_PAYMENT_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.exceptions import OrderDeletionError
from order.models.history import OrderHistory
from pay_way.enum.settlement import PaySettlement
from product.models.product import Product
from shipping.interfaces import order_detail_prefetches, shipment_relations
lazy from order.accounting.taxation import ChargeKind
lazy from order.lifecycle.follow_up import follow_up_q
lazy from order.models.item import OrderItem
lazy from order.models.payment_transaction import PaymentTransaction
lazy from order.models.vat_line import OrderVatLine


def awaiting_online_payment_q(prefix: str = "") -> Q:
    """An online-settled order whose payment is not financially final.

    ``prefix`` reaches the order from a related model (``"order__"``). The
    database form of "the shopper still owes money through a hosted flow",
    and of ``Order.awaits_online_payment`` for one row.
    """
    return Q(**{f"{prefix}pay_way__settlement": PaySettlement.ONLINE}) & ~Q(
        **{f"{prefix}payment_status__in": SETTLED_PAYMENT_STATUSES}
    )


def for_nothing_q() -> Q:
    """Orders that closed unpaid and are for nothing since, as a ``Q``:
    ``order.closed_unpaid.had_closed_unpaid``, now."""
    return Q(closed_unpaid_at__isnull=False, sale_restored_at__isnull=True)


def ships_nothing_q(prefix: str = "") -> Q:
    """Orders no parcel is to leave for, whatever their own status:

    * canceled, or refunded as an order (``ORDER_STATUSES_SHIPPING_NOTHING``);
    * paid, and the payment went back whole, whatever the pay way: an order
      for cash can have been paid online before its parcel left
      (``order.lifecycle.pay_way_change``), and a transfer comes before the
      parcel;
    * to be paid online, and the payment was canceled. Online only: that of a
      cash order is canceled when its parcel came back uncollected.

    ``prefix`` reaches the order from a related model (``"order__"``). The
    database form of ``Order.ships_nothing``."""
    return (
        Q(**{f"{prefix}status__in": ORDER_STATUSES_SHIPPING_NOTHING})
        | Q(**{f"{prefix}payment_status": PaymentStatus.REFUNDED})
        | Q(
            **{
                f"{prefix}pay_way__settlement": PaySettlement.ONLINE,
                f"{prefix}payment_status": PaymentStatus.CANCELED,
            }
        )
    )


def line_products() -> QuerySet[Product]:
    """The products of order lines, with everything ``ProductSerializer``
    reads of each. Composed of the optimizers and not ``Product.objects.
    for_list()``, which leaves out inactive products: an order keeps
    referencing one that was deactivated since."""
    return (
        Product.objects.with_translations()
        .with_category()
        .with_counts()
        .with_ordered_images()
        .with_variant_group()
        .with_product_attributes()
    )


class OrderQuerySet(OptimizedQuerySet):
    """
    Optimized QuerySet for Order model.

    Provides chainable methods for common operations and
    standardized `for_list()` and `for_detail()` methods.
    """

    def delete(self):
        raise OrderDeletionError

    def awaiting_online_payment(self) -> Self:
        """Online orders the shopper has not paid yet (see
        :func:`awaiting_online_payment_q`)."""
        return self.filter(awaiting_online_payment_q())

    def holding_stock_for_online_payment(self) -> Self:
        """PENDING orders still owed through a hosted flow.

        Each one holds its stock until it is paid or closed, whatever its
        last attempt did. ``auto_cancel_stuck_pending_orders`` cancels one
        whose payment is pending past its hold or failed; one whose payment
        is processing waits for its final webhook or a cancel by the
        customer, and holds its stock until then.
        What the per-customer limit and the pile-up alert count. A canceled
        order is not PENDING, and its payment is settled on the way out
        (``Order.settle_unpaid_payment``).
        """
        return self.awaiting_online_payment().pending()

    def purchased(self) -> Self:
        """Orders that were a completed purchase: paid, or handed over, and
        neither canceled nor given back since. What makes someone a customer
        of the store for its marketing email (law 3471/2006 art. 11(3),
        ``cart.checkout_reminder``)."""
        return self.filter(
            Q(
                payment_status__in=(
                    PaymentStatus.COMPLETED,
                    PaymentStatus.PARTIALLY_REFUNDED,
                )
            )
            | Q(status__in=(OrderStatus.DELIVERED, OrderStatus.COMPLETED))
        ).exclude(
            Q(status__in=ORDER_STATUSES_SHIPPING_NOTHING)
            | Q(status=OrderStatus.RETURNED)
            | Q(payment_status__in=PAYMENT_STATUSES_KEEPING_NOTHING)
        )

    def from_campaign(self, campaign_id: int | Combinable) -> Self:
        """Orders placed in a visit that came from a link of newsletter
        campaign *campaign_id* (``newsletter.mail.utm_campaign``). The tag is
        the shopper's to change, so this is a figure, never a proof."""
        prefix = Concat(
            Cast(
                campaign_id
                if isinstance(campaign_id, Combinable)
                else Value(campaign_id),
                TextField(),
            ),
            Value("-"),
        )
        return self.filter(
            attribution__source=NEWSLETTER_SOURCE,
            attribution__medium=NEWSLETTER_MEDIUM,
            attribution__campaign__startswith=prefix,
        )

    def with_purchase_time(self) -> Self:
        """Annotate ``purchase_time``: when the order became a purchase for
        an ad platform, or ``NULL`` while it is none. What the server
        reports to Google Ads (``google_ads_dm.tasks``) and what the order
        admin's click ID export writes, so the two cannot disagree.

        * Placed to be paid offline (``Order.placed_offline``): when it was
          placed.
        * Placed to be paid online: when it was paid. An order its discounts
          and gift cards covered in full was paid as it was placed.

        A later cancel or refund does not undo it, as neither takes back
        what was reported.
        """
        paid = OrderHistory.objects.settlements().filter(order=OuterRef("pk"))
        collected = PaymentTransaction.objects.filter(
            order=OuterRef("pk"), kind=PaymentTransactionKind.COD_COLLECTION
        )
        return self.annotate(
            purchase_time=Case(
                When(
                    ~Q(placed_settlement=PaySettlement.ONLINE)
                    | Q(
                        amount_due=0,
                        payment_status__in=SETTLED_PAYMENT_STATUSES,
                    ),
                    then=F("created_at"),
                ),
                # PostgreSQL's LEAST skips a NULL.
                default=Least(
                    Subquery(
                        paid.order_by("created_at").values("created_at")[:1]
                    ),
                    Subquery(
                        collected.order_by("created_at").values("created_at")[
                            :1
                        ]
                    ),
                ),
            )
        )

    def refund_owed(self) -> Self:
        """Closed orders that still hold the customer's money.

        A cancel refunds a paid order through its provider, and a refund
        the provider refuses leaves the order canceled with its payment
        still COMPLETED; a canceled order refunded only in part still owes
        the rest. A charge that arrives after the cancel
        (``PaymentReviewService.record_payment_after_cancel``) lands here too,
        and so does the cash a courier collected for an order that closed
        unpaid (``shipping.parcel_reports.record_collected_cash``), canceled or
        returned, until it has gone back.
        """
        return self.filter(
            Q(
                status=OrderStatus.CANCELED,
                payment_status__in=(
                    PaymentStatus.COMPLETED,
                    PaymentStatus.PARTIALLY_REFUNDED,
                ),
            )
            | (for_nothing_q() & Q(overcharged_at__isnull=False))
        )

    def overcharged(self) -> Self:
        """Orders the customer paid more than once (``overcharged_at``,
        kept by ``Overcharge.sync_overcharge``): the worklist for
        refunding the excess, and the filter behind it. One that closed unpaid
        and holds money is :meth:`refund_owed`'s."""
        return self.filter(~for_nothing_q(), overcharged_at__isnull=False)

    def receipt_deferred(self) -> Self:
        """Orders whose receipt waits for a refund claim to resolve
        (``order.accounting.receipt_rules.ReceiptDeferred`` marks them): the
        store dashboard's alert and the admin's "Receipt waiting for a
        refund" filter."""
        return self.filter(metadata__contains={ReceiptFlag.DEFERRED: True})

    def awaiting_chargeback_decision(self) -> Self:
        """Orders with a lost dispute whose goods staff have not yet said
        came back or stayed (``ChargebackDecision``): the worklist the
        dashboard counts, and the filter behind it."""
        return self.filter(
            payment_transactions__kind=PaymentTransactionKind.CHARGEBACK,
            payment_transactions__decision__isnull=True,
        ).distinct()

    def needing_follow_up(self, now=None) -> Self:
        """Orders that need follow-up (waited ``ORDER_FOLLOW_UP_DAYS``
        days, open behind a canceled parcel, or with a parcel that is late at
        its carrier): the one rule behind the
        admin badge, filter and counter (``order.lifecycle.follow_up``)."""

        return self.filter(follow_up_q(now))

    def with_follow_up(self, now=None) -> Self:
        """Annotate ``needs_follow_up`` with the same rule, for a list
        that shows the flag without a query per row."""

        # ``Case`` rather than the bare ``Q``: the rule joins the carrier
        # shipment, and an order with none reads NULL there, so a bare
        # ``Q`` would annotate it NULL instead of False.
        return self.annotate(
            needs_follow_up=Case(
                When(follow_up_q(now), then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )

    def with_user(self) -> Self:
        """Select related user for order."""
        return self.select_related("user")

    def with_payment_info(self) -> Self:
        """Select related payment, location and carrier info."""
        return self.select_related(
            "pay_way", "country", "region", "shipping_provider"
        )

    def with_attribution(self) -> Self:
        """Select related acquisition source. A reverse one-to-one, so an
        order without a row caches ``None`` instead of querying again."""
        return self.select_related("attribution")

    def with_shipments(self) -> Self:
        """Select related carrier shipment rows. Reverse one-to-ones, so an
        order without a row caches ``None`` instead of querying again —
        what ``Order.can_be_canceled_by_customer`` reads per order. Every
        carrier's (``shipment_relation``); none to join leaves the queryset
        as it is, as ``select_related()`` with no names joins every FK."""
        relations = shipment_relations()
        return self.select_related(*relations) if relations else self

    def _enriched_items_prefetch(self) -> Prefetch:
        """Prefetch ``items`` with each item's product enriched for the
        embedded ``ProductSerializer`` — translations, category/vat/brand,
        review/likes counts, images, variant group and attributes — so serializing the
        order's line items stays O(1) queries (G0226).

        Both the list (``OrderSerializer``) and detail
        (``OrderDetailSerializer``) responses embed
        ``OrderItemDetailSerializer`` → the full ``ProductSerializer``, so
        both tiers need the same enrichment (``line_products``).
        """
        return Prefetch(
            "items",
            queryset=OrderItem.objects.prefetch_related(
                Prefetch("product", queryset=line_products())
            ),
        )

    def with_items(self) -> Self:
        """Prefetch order items with fully enriched product data."""
        return self.prefetch_related(self._enriched_items_prefetch())

    def with_items_basic(self) -> Self:
        """Prefetch order items for list views (same enrichment as
        ``with_items`` — both tiers embed the full product serializer)."""
        return self.prefetch_related(self._enriched_items_prefetch())

    def with_counts(self) -> Self:
        """Annotate with item counts for efficient property access."""
        return self.annotate(
            _items_count=Count("items", distinct=True),
            _total_quantity=Sum("items__quantity"),
        )

    def with_total_amounts(self) -> Self:
        """Annotate with calculated total amounts.

        ``items_currencies`` travels with the sum because ``SUM`` ignores
        ``price_currency``: ``Order.total_price_items`` labels the total
        with it and refuses lines that disagree.
        """
        return self.annotate(
            items_total=Sum(
                ExpressionWrapper(
                    F("items__price") * F("items__quantity"),
                    output_field=MoneyField(max_digits=11, decimal_places=2),
                )
            ),
            items_currencies=ArrayAgg(
                "items__price_currency", distinct=True, default=[]
            ),
        )

    def with_vat_total(self) -> Self:
        """Annotate ``vat_total_amount``, the sum of the order's VAT lines,
        which ``Order.vat_total`` reads instead of fetching the lines."""
        return self._with_vat_line_sum("vat_total_amount", "vat")

    def with_shipping_net(self) -> Self:
        """Annotate ``shipping_net_amount``, the net of the order's shipping
        VAT lines, which ``Order.shipping_net`` reads instead of fetching
        the lines."""
        return self._with_vat_line_sum(
            "shipping_net_amount", "net", kind=ChargeKind.SHIPPING
        )

    def _with_vat_line_sum(
        self, annotation: str, column: str, **line_filters: str
    ) -> Self:
        """Annotate the sum of ``column`` over the order's VAT lines: one
        subquery, not a join that would multiply the item sums above."""
        per_order = (
            OrderVatLine.objects.filter(order=OuterRef("pk"), **line_filters)
            .order_by()
            .values("order")
            .annotate(total=Sum(column))
            .values("total")
        )
        return self.annotate(
            **{
                annotation: Coalesce(
                    Subquery(per_order),
                    Value(0),
                    output_field=DecimalField(max_digits=11, decimal_places=2),
                )
            }
        )

    def for_list(self) -> Self:
        """
        Optimized queryset for list views.

        Includes user, payment info, carrier shipments, counts, and
        pre-aggregated item totals so that Order.total_price_items avoids
        extra DB queries.
        """
        return (
            self.with_user()
            .with_payment_info()
            .with_attribution()
            .with_shipments()
            .with_items_basic()
            .with_counts()
            .with_total_amounts()
        )

    def for_detail(self) -> Self:
        """
        Optimized queryset for detail views.

        Includes everything from for_list() plus full item details and
        an eager-load of the linked shipping_provider row + the rows every
        carrier's detail reads (``order_detail_prefetches``), so the Order
        detail serializer never N+1s on a carrier's shipment.

        ``with_total_amounts()`` matters as much here as on the list.
        ``Order.total_price_items`` is annotation-backed only when the
        annotation is present; without it every read falls back to an
        aggregate plus a currency lookup — two round trips that
        ``aggregate()`` takes outside the prefetch cache — and the detail
        serializer reads it three or four times per response.
        """

        return (
            self.with_user()
            .with_payment_info()
            .with_attribution()
            .with_items()
            .with_counts()
            .with_total_amounts()
            .with_vat_total()
            .with_shipping_net()
            .select_related("shipping_provider")
            .prefetch_related(
                Prefetch(
                    "history",
                    queryset=OrderHistory.objects.select_related(
                        "user"
                    ).order_by("created_at"),
                ),
                *order_detail_prefetches(),
                "receipts",
            )
        )

    def for_tracking(self) -> Self:
        """Queryset for an order lookup (``OrderTrackingSerializer``).

        The lookup reads the order's own columns and its lines' snapshot
        (name, SKU, price, quantity), never a line's product, the
        customer, the history or the invoice, so it prefetches the bare
        lines. The carriers' shipments are joined: they say whether its
        number is of a canceled voucher (``order.couriers.parcel_number``).
        ``with_total_amounts()`` keeps
        ``total_price_items`` off the aggregate the pricing breakdown
        would otherwise run for each read, ``with_vat_total()`` its VAT
        off a read of the VAT lines.
        """
        return (
            self.with_total_amounts()
            .with_vat_total()
            .select_related(*shipment_relations())
            .prefetch_related("items")
        )

    # Status filter methods
    def pending(self) -> Self:
        return self.filter(status=OrderStatus.PENDING)

    def processing(self) -> Self:
        return self.filter(status=OrderStatus.PROCESSING)

    def shipped(self) -> Self:
        return self.filter(status=OrderStatus.SHIPPED)

    def delivered(self) -> Self:
        return self.filter(status=OrderStatus.DELIVERED)

    def completed(self) -> Self:
        return self.filter(status=OrderStatus.COMPLETED)

    def canceled(self) -> Self:
        return self.filter(status=OrderStatus.CANCELED)

    def returned(self) -> Self:
        return self.filter(status=OrderStatus.RETURNED)

    def refunded(self) -> Self:
        return self.filter(status=OrderStatus.REFUNDED)


class OrderManager(OptimizedManager):
    """
    Manager for Order model with optimized queryset methods.

    Usage in ViewSet:
        def get_queryset(self):
            if self.action == "list":
                return Order.objects.for_list()
            return Order.objects.for_detail()
    """

    queryset_class = OrderQuerySet

    def for_list(self) -> OrderQuerySet:
        """Return optimized queryset for list views."""
        return OrderQuerySet(self.model, using=self._db).for_list()

    def for_detail(self) -> OrderQuerySet:
        """Return optimized queryset for detail views."""
        return OrderQuerySet(self.model, using=self._db).for_detail()

    def for_tracking(self) -> OrderQuerySet:
        """Return the queryset an order lookup reads."""
        return OrderQuerySet(self.model, using=self._db).for_tracking()

    def with_purchase_time(self) -> OrderQuerySet:
        """Orders with their purchase time."""
        queryset = self.get_queryset()
        assert isinstance(queryset, OrderQuerySet)
        return queryset.with_purchase_time()
