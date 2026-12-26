"""Gift cards: stored-value payment instruments.

A gift card is NOT a discount — it is an accounting liability with an
append-only transaction ledger (the loyalty ``PointsTransaction``
pattern). Balance is ALWAYS derived by summing the ledger; there is no
cached balance column to drift. Redemption reduces what the payment
provider charges, never the taxable order value (multi-purpose voucher:
VAT is due at redemption on the goods, the card sale itself is not a
goods sale and is never submitted to myDATA).
"""

from collections.abc import Collection
from decimal import Decimal

from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from djmoney.models.fields import MoneyField
from djmoney.money import Money

from core import store_settings, withdrawal_period
from core.models import FeaturePauseModel, TimeStampMixinModel, UUIDModel
from core.utils.i18n import get_user_language
from giftcard.enum import (
    GiftCardDisputeStatus,
    GiftCardPurchaseStatus,
    GiftCardSource,
    GiftCardStatus,
    GiftCardTransactionKind,
    GiftCardWithdrawalStatus,
)
from giftcard.managers import GiftCardManager
from order.enum.dispute import DisputeReading
from order.enum.withdrawal import OrderWithdrawalRefundedBy
from tenant.staff_actors import StaffActor


class GiftCardPurchase(TimeStampMixinModel, UUIDModel):
    """A storefront gift-card purchase awaiting / holding payment.

    Deliberately NOT an ``Order`` — orders drag stock, shipping,
    courier dispatch and the AADE retail-receipt pipeline behind them,
    all wrong for a multi-purpose voucher sale.
    """

    id = models.BigAutoField(primary_key=True)
    buyer = models.ForeignKey(
        "user.UserAccount",
        related_name="gift_card_purchases",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name=_("Buyer"),
    )
    buyer_email = models.EmailField(_("Buyer Email"))
    amount = MoneyField(_("Amount"), max_digits=11, decimal_places=2)
    recipient_email = models.EmailField(_("Recipient Email"))
    recipient_name = models.CharField(
        _("Recipient Name"), max_length=255, blank=True, default=""
    )
    sender_name = models.CharField(
        _("Sender Name"), max_length=255, blank=True, default=""
    )
    message = models.TextField(_("Message"), blank=True, default="")
    deliver_at = models.DateTimeField(
        _("Deliver At"),
        null=True,
        blank=True,
        help_text=_("Empty means deliver immediately after payment"),
    )
    language_code = models.CharField(
        _("Language"),
        max_length=10,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "Language the card was bought in, used for its emails; empty "
            "means the buyer's account language, else the store's"
        ),
    )
    status = models.CharField(
        _("Status"),
        max_length=10,
        choices=GiftCardPurchaseStatus.choices,
        default=GiftCardPurchaseStatus.PENDING,
    )
    provider_code = models.CharField(
        _("Provider Code"), max_length=50, blank=True, default=""
    )
    payment_id = models.CharField(
        _("Payment ID"), max_length=255, blank=True, default=""
    )
    # The provider's id of the transaction that paid for the purchase (Viva:
    # the TransactionId, ``payment_id`` being the order code; Stripe: the
    # PaymentIntent id again). A later dispute names the payment by it.
    provider_transaction_id = models.CharField(
        _("Provider Transaction ID"),
        max_length=255,
        blank=True,
        default="",
        db_default="",
    )
    # Where its disputes stand together (``giftcard.disputes``, the only
    # writer): lost once one is, which is final, else open while one is. A
    # refund that fails while it is open or lost is not paid again: the
    # buyer's bank pays them (``docs/order/withdrawal.md`` §7.6).
    dispute_status = models.CharField(
        _("Payment dispute"),
        max_length=10,
        choices=GiftCardDisputeStatus.choices,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    # Since when the cards are, or last were, on hold: a win gives them that
    # time back.
    disputed_at = models.DateTimeField(
        _("Disputed since"), null=True, blank=True, editable=False
    )
    # Once the payment is reversed: the value spent from the card(s) and not
    # returned, plus what staff paid the buyer. Money the merchant lost that
    # no void can recover; staff reconcile it.
    unrecovered_amount = models.DecimalField(
        _("Unrecovered Amount"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
    )
    # What the provider has refunded of this purchase's payment so far, in
    # the purchase's currency. The card is the whole purchase, so it is
    # voided only once the refunds add up to ``amount``; a part refund
    # leaves the value the buyer still owns alone.
    refunded_amount = models.DecimalField(
        _("Refunded Amount"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
    )

    # What staff recorded as paid to the buyer outside the provider, when
    # they marked a withdrawal refunded.
    refunded_by_staff = models.DecimalField(
        _("Paid by staff"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
        editable=False,
    )
    #: How long the buyer may withdraw from the purchase, fixed when it was
    #: made (the term they were shown), as ``Order.withdrawal_period_days``.
    withdrawal_period_days = models.SmallIntegerField(
        _("Withdrawal period (days)"),
        default=withdrawal_period.LEGAL_WITHDRAWAL_DAYS,
        db_default=withdrawal_period.LEGAL_WITHDRAWAL_DAYS,
        editable=False,
    )
    gift_cards: RelatedManager[GiftCard]
    disputes: RelatedManager[GiftCardDispute]
    withdrawals: RelatedManager[GiftCardWithdrawal]

    # No index: nothing looks purchases up by it, and a version is never
    # deleted while a purchase points at it.
    terms_version = models.ForeignKey(
        "page_config.LegalDocumentVersion",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        db_index=False,
        editable=False,
        related_name="+",
        verbose_name=_("Terms of use version"),
        help_text=_(
            "The version of the store's terms of use the purchase was made "
            "under. Empty for a purchase that recorded none."
        ),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Gift Card Purchase")
        verbose_name_plural = _("Gift Card Purchases")
        ordering = ["-created_at"]
        db_table = "giftcard_purchase"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    withdrawal_period_days__gte=withdrawal_period.LEGAL_WITHDRAWAL_DAYS
                ),
                name="giftcard_purchase_wd_days_min",
            ),
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["status"], name="giftcard_purchase_status_ix"),
            BTreeIndex(
                fields=["payment_id"], name="giftcard_purchase_payment_ix"
            ),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding:
            self.withdrawal_period_days = (
                withdrawal_period.withdrawal_period_days(
                    int(store_settings.store_setting("RETURN_WINDOW_DAYS"))
                )
            )
        super().save(*args, **kwargs)

    @property
    def email_language(self) -> str:
        """The language the card was bought in, else the buyer's, else the
        store's."""
        return self.language_code or get_user_language(self.buyer)

    def __str__(self):
        return gettext("Gift card purchase %(amount)s → %(email)s") % {
            "amount": self.amount,
            "email": self.recipient_email,
        }


class GiftCard(TimeStampMixinModel, UUIDModel):
    id = models.BigAutoField(primary_key=True)
    code = models.CharField(
        _("Code"),
        max_length=32,
        unique=True,
        help_text=_("Crypto-random, uppercased; the bearer secret"),
    )
    initial_value = MoneyField(
        _("Initial Value"), max_digits=11, decimal_places=2
    )
    status = models.CharField(
        _("Status"),
        max_length=10,
        choices=GiftCardStatus.choices,
        default=GiftCardStatus.ACTIVE,
    )
    expires_at = models.DateTimeField(
        _("Expires At"),
        null=True,
        blank=True,
        help_text=_(
            "Empty when the card is issued: set from the store setting “How "
            "long a gift card lasts”. Empty on an issued card: never expires."
        ),
    )
    source = models.CharField(
        _("Source"),
        max_length=10,
        choices=GiftCardSource.choices,
        default=GiftCardSource.ADMIN,
    )
    issued_to = models.ForeignKey(
        "user.UserAccount",
        related_name="gift_cards",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        help_text=_(
            "Optional account link — lets the shopper see the card "
            "under 'My gift cards'. Redemption only needs the code."
        ),
        verbose_name=_("Issued To"),
    )
    recipient_email = models.EmailField(
        _("Recipient Email"), blank=True, default=""
    )
    recipient_name = models.CharField(
        _("Recipient Name"), max_length=255, blank=True, default=""
    )
    sender_name = models.CharField(
        _("Sender Name"), max_length=255, blank=True, default=""
    )
    message = models.TextField(_("Message"), blank=True, default="")
    deliver_at = models.DateTimeField(_("Deliver At"), null=True, blank=True)
    delivered_at = models.DateTimeField(
        _("Delivered At"), null=True, blank=True
    )
    # The last attempt to email the card: the uuid of its ``EmailLog`` row,
    # by which a later report of a bounce finds the card
    # (``giftcard.delivery``). No index: a bounce is rare and the table small.
    delivery_ref = models.UUIDField(
        _("Last delivery attempt"), null=True, blank=True, editable=False
    )
    delivery_refused_at = models.DateTimeField(
        _("Last attempt failed at"), null=True, blank=True, editable=False
    )
    delivery_refusals = models.SmallIntegerField(
        _("Refused delivery attempts"),
        default=0,
        db_default=0,
        editable=False,
        help_text=_(
            "How many times in a row the recipient's address refused the "
            "card's email. After a few it is not sent again until you "
            "correct the address or resend it."
        ),
    )
    delivery_failures = models.SmallIntegerField(
        _("Delivery attempts the email provider failed"),
        default=0,
        db_default=0,
        editable=False,
        help_text=_(
            "How many times in a row the email provider took the card's "
            "email and could not send it. It is tried again every day."
        ),
    )
    expiry_reminder_sent_at = models.DateTimeField(
        _("Expiry Reminder Sent At"),
        null=True,
        blank=True,
        help_text=_(
            "Stamped by the daily reminder sweep so each card is "
            "reminded exactly once"
        ),
    )
    purchase = models.ForeignKey(
        GiftCardPurchase,
        related_name="gift_cards",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name=_("Purchase"),
    )

    transactions: RelatedManager[GiftCardTransaction]
    objects: GiftCardManager = GiftCardManager()

    class Meta(TypedModelMeta):
        verbose_name = _("Gift Card")
        verbose_name_plural = _("Gift Cards")
        ordering = ["-created_at"]
        db_table = "giftcard"
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["status"], name="giftcard_status_ix"),
            BTreeIndex(fields=["issued_to"], name="giftcard_issued_to_ix"),
            BTreeIndex(fields=["expires_at"], name="giftcard_expires_ix"),
            BTreeIndex(
                fields=["recipient_email"], name="giftcard_recipient_ix"
            ),
        ]

    def __str__(self):
        # The code alone: the balance is a SUM over the ledger, and a
        # card is named in lists, filters and selects by the dozen.
        return self.code

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    @property
    def balance(self) -> Money:
        """Derived: the signed sum of the ledger, floored at zero.

        A list queryset annotates ``ledger_total`` (``GiftCardAdmin``) so
        a page of cards costs no SUM per row.
        """
        if "ledger_total" in self.__dict__:
            total = self.__dict__["ledger_total"] or Decimal(0)
        else:
            total = self.transactions.aggregate(total=Sum("amount"))[
                "total"
            ] or Decimal(0)
        return self._floored(total)

    def balance_without(self, order_ids: Collection[int]) -> Money:
        """:attr:`balance` as if the orders *order_ids* had never been
        paid with the card: what they hold is there again."""
        total = self.transactions.exclude(order_id__in=order_ids).aggregate(
            total=Sum("amount")
        )["total"]
        return self._floored(total or Decimal(0))

    def _floored(self, total: Decimal) -> Money:
        return Money(max(total, Decimal(0)), self.initial_value.currency)

    @property
    def is_expired(self) -> bool:
        """Whether its validity ran out. The time on hold does not count
        (``giftcard.disputes``), so a held card is judged as of the moment it
        was put on hold."""
        if self.expires_at is None:
            return False
        moment = timezone.now()
        if self.purchase is not None and self.is_on_hold:
            moment = self.purchase.disputed_at or moment
        return self.expires_at <= moment

    @property
    def is_redeemable(self) -> bool:
        return self.redeems(self.balance)

    @property
    def is_on_hold(self) -> bool:
        """A dispute of the payment that bought the card is open, so nothing
        is taken from it: if it is lost, what was spent is the store's
        loss."""
        return (
            self.purchase is not None
            and self.purchase.dispute_status == GiftCardDisputeStatus.OPEN
        )

    def redeems(self, balance: Money) -> bool:
        """Whether the card can pay from *balance*."""
        return self.has_value(balance) and not self.is_on_hold

    def has_value(self, balance: Money) -> bool:
        """Whether *balance* is there to pay with, on hold or not."""
        return (
            self.status == GiftCardStatus.ACTIVE
            and not self.is_expired
            and balance.amount > 0
        )


class GiftCardTransaction(TimeStampMixinModel):
    """Append-only ledger row. Never update or delete — corrections
    are new ADJUST rows, exactly like loyalty's PointsTransaction.

    An order can be refunded onto a card in parts, so it holds any number
    of REFUND_CREDIT rows per card that name their refund attempt (one per
    card per order that does not: the whole redemption of a cancel). What a card is still owed for an order
    is what it gave (REDEEM) less what came back (REFUND_CREDIT), read and
    written under the card's row lock (``GiftCardService.credit_refund``):
    that, not a unique constraint, is what stops a credit being made twice.
    """

    id = models.BigAutoField(primary_key=True)
    gift_card = models.ForeignKey(
        GiftCard,
        related_name="transactions",
        on_delete=models.PROTECT,
        verbose_name=_("Gift Card"),
    )
    kind = models.CharField(
        _("Kind"),
        max_length=15,
        choices=GiftCardTransactionKind.choices,
    )
    amount = models.DecimalField(
        _("Amount"),
        max_digits=11,
        decimal_places=2,
        help_text=_(
            "Signed: positive adds balance (issue/refund credit), "
            "negative removes it (redeem/expire)"
        ),
    )
    order = models.ForeignKey(
        "order.Order",
        related_name="gift_card_transactions",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name=_("Order"),
    )
    refund_attempt = models.ForeignKey(
        "order.RefundAttempt",
        related_name="gift_card_transactions",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        # No index: nothing looks a credit up by the refund that made it,
        # and building one is a lock on a live ledger.
        db_index=False,
        verbose_name=_("Refund attempt"),
        help_text=_("The refund that returned this credit, when it was one."),
    )
    created_by_id = models.BigIntegerField(
        _("Created By"),
        null=True,
        blank=True,
        help_text=_(
            "Admin who made a manual adjustment. Id of a platform staff account (public schema), not a store user. Read it through the matching accessor."
        ),
    )
    created_by = StaffActor()
    description = models.CharField(
        _("Description"), max_length=255, blank=True, default=""
    )
    withdrawal = models.ForeignKey(
        "giftcard.GiftCardWithdrawal",
        related_name="closing_entries",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        # No index: read only through the card's own rows.
        db_index=False,
        verbose_name=_("Withdrawal"),
        help_text=_(
            "Set on the entry that empties a card whose withdrawal was "
            "refunded: it is not value the card was used for."
        ),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Gift Card Transaction")
        verbose_name_plural = _("Gift Card Transactions")
        ordering = ["-created_at"]
        db_table = "giftcard_transaction"
        constraints = [
            # One redemption per card per order — the idempotency
            # anchor for retried order-create transactions.
            models.UniqueConstraint(
                fields=["gift_card", "order"],
                condition=models.Q(kind="REDEEM"),
                name="unique_giftcard_redeem_per_order",
            ),
            # What the previous release's constraint guarded, kept for the
            # rows it writes: a credit made by the whole-redemption path
            # (a cancel) names no refund attempt, and one per card per
            # order is all it ever writes. A credit that names its refund
            # (a part of a value-based refund) is not limited, because an
            # order is refunded onto a card in parts.
            models.UniqueConstraint(
                fields=["gift_card", "order"],
                condition=models.Q(
                    kind="REFUND_CREDIT", refund_attempt__isnull=True
                ),
                name="unique_giftcard_whole_refund_per_order",
            ),
        ]
        indexes = [
            # Explicit names: the mixin's %(class)s naming exceeds the
            # 32-char index-name cap for this class name (models.E034).
            BTreeIndex(fields=["created_at"], name="giftcard_tx_created_ix"),
            BTreeIndex(fields=["updated_at"], name="giftcard_tx_updated_ix"),
            BTreeIndex(fields=["gift_card"], name="giftcard_tx_card_ix"),
            BTreeIndex(fields=["kind"], name="giftcard_tx_kind_ix"),
            BTreeIndex(fields=["order"], name="giftcard_tx_order_ix"),
        ]

    def __str__(self):
        return gettext("%(kind)s %(amount)s on gift card %(card)s") % {
            "kind": self.get_kind_display(),
            "amount": self.amount,
            "card": self.gift_card_id,
        }


class GiftCardWithdrawal(TimeStampMixinModel, UUIDModel):
    """A buyer's statement that they withdraw from a gift card purchase
    (art. 11a of Directive 2011/83/EU), written by ``giftcard.withdrawals``
    alone. It pays nothing: staff refund the buyer in the payment provider's
    dashboard. ``uuid`` is the sender's one-time key."""

    id = models.BigAutoField(primary_key=True)
    purchase = models.ForeignKey(
        GiftCardPurchase,
        related_name="withdrawals",
        on_delete=models.PROTECT,
        verbose_name=_("Purchase"),
    )
    full_name = models.CharField(_("Full name"), max_length=255)
    email = models.EmailField(
        _("Email"),
        max_length=255,
        help_text=_("Where the acknowledgement of the statement went."),
    )
    reason = models.TextField(
        _("Reason"),
        blank=True,
        default="",
        db_default="",
        help_text=_("Optional: a customer never has to give one."),
    )
    submitted_at = models.DateTimeField(
        _("Submitted at"), default=timezone.now, editable=False
    )
    status = models.CharField(
        _("Status"),
        max_length=20,
        choices=GiftCardWithdrawalStatus.choices,
        default=GiftCardWithdrawalStatus.SUBMITTED,
    )
    refunded_by = models.CharField(
        _("Refunded by"),
        max_length=10,
        choices=OrderWithdrawalRefundedBy.choices,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    staff_note = models.TextField(
        _("Staff note"),
        blank=True,
        default="",
        db_default="",
        help_text=_("For the store's staff only; never shown to the customer."),
    )
    card_was_active = models.BooleanField(
        _("Card was active"),
        editable=False,
        help_text=_("Whether the card was active when it was blocked."),
    )
    refunded_since = models.DecimalField(
        _("Refunded by the provider since the statement"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
        editable=False,
    )
    owed_at_submit = models.DecimalField(
        _("Owed at the statement"),
        max_digits=11,
        decimal_places=2,
        editable=False,
    )
    personal_data_erased_at = models.DateTimeField(
        _("Personal data erased at"), null=True, blank=True, editable=False
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Gift card withdrawal")
        verbose_name_plural = _("Gift card withdrawals")
        ordering = ["-submitted_at", "-id"]
        db_table = "giftcard_withdrawal"
        indexes = [
            # Explicit names: the mixin's %(class)s naming exceeds the
            # 30-char index-name cap for this class name.
            BTreeIndex(fields=["created_at"], name="giftcard_wd_created_ix"),
            BTreeIndex(fields=["updated_at"], name="giftcard_wd_updated_ix"),
            BTreeIndex(fields=["status"], name="giftcard_wd_status_ix"),
            BTreeIndex(fields=["submitted_at"], name="giftcard_wd_submit_ix"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["purchase"],
                condition=~models.Q(status=GiftCardWithdrawalStatus.REJECTED),
                name="giftcard_wd_one_standing",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status=GiftCardWithdrawalStatus.REFUNDED)
                    & ~models.Q(refunded_by="")
                )
                | (
                    ~models.Q(status=GiftCardWithdrawalStatus.REFUNDED)
                    & models.Q(refunded_by="")
                ),
                name="giftcard_wd_refunded_by_status",
            ),
        ]

    def __str__(self) -> str:
        return gettext(
            "Withdrawal %(id)s of gift card purchase %(purchase)s"
        ) % {
            "id": self.pk,
            "purchase": self.purchase_id,
        }


class GiftCardDispute(TimeStampMixinModel):
    """One dispute of a purchase's payment, written by ``giftcard.disputes``
    alone. A payment can have several at once (Stripe), and their reports
    arrive in any order, so each keeps its own standing."""

    id = models.BigAutoField(primary_key=True)
    purchase = models.ForeignKey(
        GiftCardPurchase,
        related_name="disputes",
        on_delete=models.PROTECT,
        verbose_name=_("Purchase"),
    )
    dispute_id = models.CharField(
        _("Dispute ID"),
        max_length=255,
        help_text=_(
            "The payment provider's id of the dispute; for Viva, which "
            "numbers none, the id of the disputed payment."
        ),
    )
    status = models.CharField(
        _("Status"),
        max_length=10,
        choices=GiftCardDisputeStatus.choices,
    )
    opened_at = models.DateTimeField(
        _("Opened"),
        null=True,
        blank=True,
        help_text=_("Empty when only its end was reported."),
    )
    closed_at = models.DateTimeField(_("Closed"), null=True, blank=True)
    closed_by_id = models.BigIntegerField(
        _("Closed by"),
        null=True,
        blank=True,
        help_text=_(
            "Staff member who recorded how it ended; empty when the provider "
            "reported it. Id of a platform staff account (public schema), not "
            "a store user. Read it through the matching accessor."
        ),
    )
    closed_by = StaffActor()
    close_reason = models.CharField(
        _("Reason"), max_length=255, blank=True, default="", db_default=""
    )
    provider_said = models.CharField(
        _("Provider's own state"),
        max_length=10,
        choices=DisputeReading.choices,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "What the provider last said of it, once staff had closed it."
        ),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Payment dispute")
        verbose_name_plural = _("Payment disputes")
        ordering = ["-created_at", "-id"]
        db_table = "giftcard_dispute"
        indexes = [*TimeStampMixinModel.Meta.indexes]
        constraints = [
            models.UniqueConstraint(
                fields=["purchase", "dispute_id"],
                name="giftcard_dispute_once",
            ),
        ]

    def __str__(self) -> str:
        return self.dispute_id


class GiftCardPause(FeaturePauseModel):
    """A span during which the store had gift cards switched off. When
    they come back on, every active card's expiry moves forward by it,
    so a card loses no validity while it could not be spent."""

    class Meta(FeaturePauseModel.Meta):
        verbose_name = _("Gift Card Pause")
        verbose_name_plural = _("Gift Card Pauses")
        db_table = "giftcard_pause"

    def __str__(self):
        return gettext("Gift cards off from %(start)s") % {
            "start": self.started_at
        }
