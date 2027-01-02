"""``Order``: one customer purchase, the row every order flow reads.

One unit: this is one Django model, and an order's state is one thing seen
from its columns. Part of the file is the columns (customer,
address, totals, status, payment, the agent-checkout and guest-access
fields) and the rest are the values derived from them (``is_paid``,
``remaining_amount``, ``awaits_online_payment``, ``grand_total``,
``can_be_canceled``, the guest-access rules) and the checks ``save`` and
``clean`` make so no row is stored inconsistent. Each of those reads the
same columns, so a split would move a property away from the field it
interprets, and every caller of a method on an order instance would need
to learn its new home.
"""

from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal
from typing import Any, ClassVar, cast

from django.conf import settings
from django.contrib.postgres.indexes import BTreeIndex, GinIndex
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.core.validators import validate_email
from django.db import models
from django.db.models import F, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from djmoney.models.fields import MoneyField
from djmoney.money import Money
from phonenumber_field.modelfields import PhoneNumberField

from core import store_settings, withdrawal_period
from core.canonical_uuid import canonical_uuid
from core.enum import FloorChoicesEnum, LocationChoicesEnum
from core.models import (
    MetaDataModel,
    TimeStampMixinModel,
    UUIDModel,
)
from core.utils.email import is_same_mailbox
from country import address as address_rules
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import (
    CHARGED_PAYMENT_STATUSES,
    DISPATCHED_STATUSES,
    ORDER_STATUSES_SHIPPING_NOTHING,
    PAYMENT_CLOSING_STATUSES,
    SETTLED_PAYMENT_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.exceptions import OrderDeletionError
from order.managers.order import OrderManager
from pay_way.enum.pay_way import PayWayEnum
from pay_way.enum.settlement import PaySettlement
from shipping.enum import ShippingKind
from tenant.customer_accounts import customer_accounts_on
from user.models.address_owner import AddressOwnerModel
lazy from order import edit_rules
lazy from order.accounting.taxation import ChargeKind
lazy from order.models.attribution import OrderAttribution
lazy from order.models.invoice import Invoice
lazy from order.models.item import OrderItem
lazy from order.models.legal_acceptance import OrderLegalAcceptance
lazy from order.models.payment_transaction import PaymentTransaction
lazy from order.models.retail_credit import RetailCredit
lazy from order.models.vat_line import OrderVatLine
lazy from order.models.withdrawal import OrderWithdrawal
lazy from promotion.models import PromotionRedemption
lazy from shipping.services import ShippingService

# Stamped on ``Order.metadata`` when a provider confirms a charge whose
# amount does not match the order total. The money HAS left the customer,
# so ``auto_cancel_stuck_pending_orders`` must leave the order for a human
# rather than closing it with ``refund_payment=False``. Lives here rather
# than beside either writer: the Viva webhook writes it and a Celery task
# reads it, and a task must not import a view.
AMOUNT_MISMATCH_FLAG = "viva_amount_mismatch"

# ``Order.metadata`` key holding every payment id the order was flagged for
# and the ledger was never given (another currency, an amount the provider
# would not state). ``AMOUNT_MISMATCH_FLAG`` names only the latest payment;
# a refund or dispute of an earlier one is told from an unknown payment by
# this list (``order.webhooks.unbooked_payment``).
UNBOOKED_PAYMENTS_KEY = "unbooked_payment_ids"

# ``Order.metadata`` key holding every payment id staff were already alerted
# about (``PaymentReviewService.flag_payment_mismatch``): the latest
# flag names one payment, so a first payment met again after a second one
# is told from news by this list.
MISMATCH_ALERTED_PAYMENTS_KEY = "payment_mismatch_alerted_ids"

# ``Order.metadata`` key holding every charge booked on the order after it
# was canceled (``PaymentReviewService.record_payment_after_cancel``), each
# with its method and time: one order can take several (a second payment
# link, a retry on another method), and a redelivered event for any of
# them is told from a new charge by this list.
PAYMENTS_AFTER_CANCEL_KEY = "payments_after_cancel"

# Set in an entry of that list when the order had been paid before its cancel:
# the late payment is then a second one, and the order was a purchase
# (``order.closed_unpaid``).
PAID_BEFORE_CANCEL_KEY = "paid_before_cancel"

# ``Order.metadata`` key set when the buyer submitted a payment that takes
# days to land or fail (a bank debit, ``PaymentSettlementService.
# record_payment_submitted``): the Checkout Session it was submitted in, which
# is the one the order holds, and when. Taken off when a new payment link is
# opened. The order stays PENDING, so the sweep keeps reading it.
PAYMENT_SUBMITTED_KEY = "payment_submitted"

# ``Order.metadata`` key holding the provider's references (Stripe sessions and
# intents, Viva order codes) of the payments that ended when staff changed the
# pay way: a late event of one is told from one of the payment the order waits
# for now (``order.payments.retired_payments``).
RETIRED_PAYMENTS_KEY = "retired_payments"

# ``Order.metadata`` key set once the order's lines were taken out of its
# cart before it was paid, so its settlement does not take them again from
# a cart the shopper filled since (``order.payments.cart_clear``).
CART_LINES_TAKEN_KEY = "cart_lines_taken"

# Prefix of the ``Order.metadata`` key that claims a status-update email.
# Lives here for the same reason: the email task claims it
# (``order.tasks``) and ``CheckoutService`` stamps it ahead of a transition
# that must stay silent, and the service must not import the tasks.
STATUS_UPDATE_EMAIL_SENT_FLAG = "status_update_email_sent"


def status_update_reservation_key(order_id: int, new_status: str) -> str:
    """Build the metadata key for a specific order+status combination.

    Different status transitions for the same order are independent —
    the PROCESSING email must not block the SHIPPED email.
    """
    return f"{STATUS_UPDATE_EMAIL_SENT_FLAG}_{new_status}"


# The partial unique index on ``Order.payment_id``. ``CheckoutService`` reads
# it back off a database error, to tell "this payment already has an
# order" from any other integrity failure.
PAYMENT_ID_UNIQUE_CONSTRAINT = "order_payment_id_unique"

# The partial unique index on ``Order.agent_checkout``, read back the same
# way: "this agent checkout already has an order".
AGENT_CHECKOUT_UNIQUE_CONSTRAINT = "order_agent_checkout_unique"

# The CHECK that no order's withdrawal period is below the law's.
WITHDRAWAL_PERIOD_CHECK_CONSTRAINT = "order_withdrawal_days_min"


class Order(
    AddressOwnerModel,
    TimeStampMixinModel,
    UUIDModel,
    MetaDataModel,
):
    """
    Order model representing a customer purchase.

    This model tracks all order information including customer details, shipping address,
    payment information, and order status. It inherits from several mixins:
    - AddressOwnerModel: Takes the marketing refusal of its own checkout
      along when the email is corrected
    - TimeStampMixinModel: Adds created_at and updated_at timestamps
    - UUIDModel: Adds a UUID field for guest order access
    - MetaDataModel: Provides metadata and private_metadata JSON fields

    Metadata JSON Structure:
        The metadata field stores additional order information in JSON format:
        {
            "cart_snapshot": {
                "cart_id": ...,
                "cart_uuid": "...",
                "total_items": ...,
                "total_price": "...",
                "currency": "...",
                "units_brought": {"<product id>": ...}
            },
            "cancellation": {
                "reason": "...",
                "cancelled_by": "...",
                "cancelled_at": "..."
            },
            "refunds": [
                {
                    "amount": "...",
                    "reason": "...",
                    "refunded_at": "...",
                    "refund_id": "..."
                }
            ],
            "stripe_checkout_session_id": "...",
            "webhook_events": [
                {
                    "event_id": "...",
                    "event_type": "...",
                    "processed_at": "..."
                }
            ]
        }

    Stock Reservation Tracking:
        ``metadata["stock_reservation_ids"]`` lists the StockReservation IDs
        converted to this order, linking checkout-time reservations to the
        final order (audit trail, stock-discrepancy debugging).
    """

    #: The delivery country and region drive the shipping cost and the VAT,
    #: both stamped on the order when it was priced (and, for an online
    #: order, charged). Changing either afterwards moved the destination
    #: without repricing it, so the amount paid no longer matched what the
    #: order costs: they never change (``order.edit_rules``).
    PRICED_ADDRESS_FIELDS: ClassVar[tuple[str, ...]] = ("country", "region")
    #: The rest of the buyer's delivery address: what a pickup-point order
    #: locks against an edit through the API and a courier voucher locks
    #: against every edit (``order.edit_rules``), and part of
    #: ``PERSONAL_FIELDS``.
    SHIPPING_ADDRESS_FIELDS: ClassVar[tuple[str, ...]] = (
        "street",
        "street_number",
        "address_line_2",
        "city",
        "zipcode",
        "floor",
        "location_type",
    )
    #: The invoice's counterparty: personal, and GDPR erasure keeps it only
    #: on an order whose invoice was issued (``order.privacy``), with
    #: that invoice (tax law).
    BILLING_FIELDS: ClassVar[tuple[str, ...]] = (
        "billing_vat_id",
        "billing_country",
        "billing_company_name",
        "billing_tax_office",
        "billing_activity",
        "billing_street",
        "billing_street_number",
        "billing_city",
        "billing_zipcode",
    )
    #: The buyer's own data on an order: what a data export lists and what
    #: GDPR erasure clears, ``BILLING_FIELDS`` of an issued invoice excepted
    #: (``order.privacy``). A new personal field joins here, and
    #: ``tests/unit/user/test_erasure_covers_every_order_personal_field.py``
    #: fails for one the staging anonymiser scrubs that is missing.
    PERSONAL_FIELDS: ClassVar[tuple[str, ...]] = (
        "first_name",
        "last_name",
        "email",
        "phone",
        *SHIPPING_ADDRESS_FIELDS,
        "customer_notes",
        *BILLING_FIELDS,
    )
    #: The paths inside ``metadata`` that hold the buyer's own data: the
    #: browser identity the Conversions API reads (IP address, user agent,
    #: Meta's browser and click ids), the Google Analytics client and session
    #: ids the Measurement Protocol reads, the Google Ads click id the Data
    #: Manager API reads, the reason typed when cancelling,
    #: and the checkout's fingerprint, an HMAC of the address among the rest
    #: (``order.checkout.resume``). Exported and erased with
    #: ``PERSONAL_FIELDS``.
    PERSONAL_METADATA: ClassVar[tuple[tuple[str, ...], ...]] = (
        ("meta",),
        ("ga4",),
        ("google_ads",),
        ("cancellation", "reason"),
        ("checkout_fingerprint",),
    )

    id = models.BigAutoField(primary_key=True)
    user = models.ForeignKey(
        "user.UserAccount",
        related_name="orders",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name=_("User"),
    )
    pay_way = models.ForeignKey(
        "pay_way.PayWay",
        related_name="orders",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name=_("Payment Method"),
    )
    country = models.ForeignKey(
        "country.Country",
        related_name="orders",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name=_("Country"),
    )
    region = models.ForeignKey(
        "region.Region",
        related_name="orders",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name=_("Region"),
    )
    floor = models.CharField(
        _("Floor"),
        max_length=50,
        choices=FloorChoicesEnum.choices,
        blank=True,
        default="",
    )
    location_type = models.CharField(
        _("Location Type"),
        max_length=100,
        choices=LocationChoicesEnum.choices,
        blank=True,
        default="",
    )
    email = models.EmailField(_("Email"), max_length=255)
    first_name = models.CharField(_("First Name"), max_length=255)
    last_name = models.CharField(_("Last Name"), max_length=255)
    street = models.CharField(_("Street"), max_length=255)
    street_number = models.CharField(
        _("Street Number"), max_length=255, blank=True
    )
    city = models.CharField(_("City"), max_length=255)
    zipcode = models.CharField(_("Zipcode"), max_length=255)
    # What the street line does not hold: a flat, a floor, a building
    # (UCP's ``extended_address``). Free text, separate from the notes; the
    # ACS voucher carries it in ``Delivery_Notes``, as ACS's
    # ``Recipient_Address`` is the street alone.
    address_line_2 = models.CharField(
        _("Address line 2"),
        max_length=255,
        blank=True,
        default="",
        db_default="",
    )
    phone = PhoneNumberField(_("Phone Number"))
    customer_notes = models.TextField(
        _("Customer Notes"), blank=True, default=""
    )
    status = models.CharField(
        _("Status"),
        max_length=20,
        choices=OrderStatus.choices,
        default=OrderStatus.PENDING,
    )
    shipping_price = MoneyField(
        _("Shipping Price"), max_digits=11, decimal_places=2, default=0
    )
    payment_method_fee = MoneyField(
        _("Payment Method Fee"),
        max_digits=11,
        decimal_places=2,
        default=0,
        help_text=_(
            "Fee charged by the payment method (e.g., Cash on Delivery fee)"
        ),
    )
    document_type = models.CharField(
        _("Document Type"),
        max_length=100,
        choices=OrderDocumentTypeEnum.choices,
        default=OrderDocumentTypeEnum.RECEIPT,
    )
    # What the customer owes for the order, fixed at creation from
    # ``calculate_order_total_amount()``: lines and extras, less every
    # deduction. It says nothing about what was collected, which is the
    # payment ledger's business (``PaymentLedger``). ``db_default`` as well
    # as ``default``: migrations run BEFORE the new image rolls, so the
    # release still serving INSERTs orders without this column.
    amount_due = MoneyField(
        _("Amount Due"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=Decimal(0),
        help_text=_(
            "What the customer owes for the order, fixed at creation: "
            "lines and extras, less every deduction. Not what was "
            "collected; that is on the payment ledger."
        ),
    )
    loyalty_discount = MoneyField(
        _("Loyalty Discount"),
        max_digits=11,
        decimal_places=2,
        default=0,
        help_text=_(
            "Amount deducted from the order total in exchange for loyalty "
            "points. Deducted by calculate_order_total_amount()."
        ),
    )
    discount_amount = MoneyField(
        _("Promotion Discount"),
        max_digits=11,
        decimal_places=2,
        default=0,
        help_text=_(
            "Total discount granted by promotions/coupons, snapshotted "
            "at order creation. Breakdown lives in "
            "metadata['promotions'] + PromotionRedemption rows. "
            "Deducted by calculate_order_total_amount()."
        ),
    )
    gift_card_amount = MoneyField(
        _("Gift Card Amount"),
        max_digits=11,
        decimal_places=2,
        default=0,
        help_text=_(
            "Portion of the order settled by gift-card balance. A "
            "payment, not a discount — it never reduces the taxable "
            "order value, only what the payment provider charges."
        ),
    )
    status_updated_at = models.DateTimeField(
        _("Status Updated At"), auto_now=False, null=True, blank=True
    )
    confirmed_at = models.DateTimeField(
        _("Confirmed At"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the order was confirmed and the customer and the store "
            "were told about it: when it was placed, or, for a card "
            "payment, when the payment went through. Empty for a card "
            "order that was never paid."
        ),
    )
    paid_at = models.DateTimeField(
        _("Paid at"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the payment of the order first went through. Empty while it "
            "never did, and for an order paid before this was recorded."
        ),
    )
    shipped_at = models.DateTimeField(
        _("Shipped At"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the order first left the store. The sale is counted in "
            "the month of this moment (turnover report); an order that "
            "never shipped has none."
        ),
    )
    closed_unpaid_at = models.DateTimeField(
        _("Closed unpaid at"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the order was canceled or its parcel came back with its "
            "payment never collected. The turnover report takes the whole "
            "sale of a shipped order back at this moment; it never changes, "
            "whatever is given back later."
        ),
    )
    sale_restored_at = models.DateTimeField(
        _("Sale put back at"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When staff said that the customer kept the goods of an order "
            "whose sale had been undone (it closed unpaid, or all that was "
            "paid for it went back) and paid for them in cash. The turnover "
            "report takes the sale back in at this moment."
        ),
    )
    overcharged_at = models.DateTimeField(
        _("Overcharged at"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "Set while the payment ledger holds more money for the order "
            "than it is for (a customer paid twice). Cleared when refunds "
            "bring it back. Nothing is refunded automatically."
        ),
    )
    review_request_sent_at = models.DateTimeField(
        _("Review request sent at"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the reminder to review this order's products was settled: "
            "sent, or skipped because there was nothing left to ask for or "
            "the customer opted out. The reminder is never sent twice."
        ),
    )
    payment_id = models.CharField(
        _("Payment ID"), max_length=255, blank=True, null=True, default=""
    )
    agent_checkout = models.UUIDField(
        _("Agent checkout"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "The agent gateway's checkout that placed this order. A "
            "checkout places one order: a repeat of its order creation "
            "is answered with this order."
        ),
    )
    payment_status = models.CharField(
        _("Payment Status"),
        max_length=50,
        blank=True,
        choices=PaymentStatus.choices,
        default=PaymentStatus.PENDING,
    )
    payment_hold_expires_at = models.DateTimeField(
        _("Payment Hold Expires At"),
        null=True,
        blank=True,
        help_text=_(
            "When the payment link or session last opened for this order "
            "stops being payable. The stock stays reserved until then "
            "(plus a short grace window), after which the order is "
            "canceled if still unpaid. Empty until a payment is opened."
        ),
    )
    # The gateway that took the charge; ``pay_way`` is the method the
    # shopper chose, labelled "Payment Method" like its admin section.
    payment_method = models.CharField(
        _("Payment Gateway"), max_length=50, blank=True, default=""
    )
    pay_way_key = models.CharField(
        _("Pay Way Key"),
        max_length=50,
        blank=True,
        default="",
        choices=PayWayEnum.choices,
        help_text=_(
            "Snapshot of which payment method the shopper chose, as the "
            "``PayWayEnum`` key. Distinct from ``payment_method``, which "
            "records the gateway that processed the charge (``stripe``, "
            "``viva_wallet``, ``acs_cod``) and is written later by the "
            "payment-confirmation handlers — two different questions. "
            "Snapshotted because ``pay_way`` is ``SET_NULL``: deleting "
            "the row would otherwise erase what the customer picked, "
            "and renaming its key would rewrite history. Also what the "
            "storefront renders, since the API cannot localise (see "
            "``PayWay.display_name``)."
        ),
    )
    # ── B2B billing identity (snapshotted on the order) ──────────
    # Populated only when the buyer is issuing a proper ``Τιμολόγιο
    # Πώλησης`` (``document_type=INVOICE`` + a real VAT number).
    # Kept as denormalised columns here rather than FK'd to
    # ``UserAddress`` because: (a) guests have no UserAccount, (b) the
    # invoice snapshot must survive later profile edits, (c) the tax
    # register is attached to the Order row, not the user.
    billing_vat_id = models.CharField(
        _("Billing VAT ID"),
        max_length=12,
        blank=True,
        default="",
        help_text=_(
            "Buyer's tax number (ΑΦΜ) — required when issuing an "
            "invoice (vs. a retail receipt). 9 digits for Greek ΑΦΜ, "
            "no ``EL`` / ``GR`` prefix."
        ),
    )
    billing_country = models.CharField(
        _("Billing Country"),
        max_length=2,
        blank=True,
        default="",
        help_text=_(
            "ISO 3166-1 alpha-2 country code for the buyer's tax "
            "identity. A blank value means the buyer did not state one "
            "(informational, for staff who issue the invoice)."
        ),
    )
    # Company requisites for the invoice document (PDF + the tenant's
    # ERP handoff). Deliberately NOT in the myDATA counterpart block —
    # AADE forbids <name>/<address> for domestic counterparts (error
    # 220); the registry resolves them from the ΑΦΜ.
    billing_company_name = models.CharField(
        _("Billing Company Name"), max_length=255, blank=True, default=""
    )
    billing_tax_office = models.CharField(
        _("Billing Tax Office (ΔΟΥ)"), max_length=100, blank=True, default=""
    )
    billing_activity = models.CharField(
        _("Billing Business Activity"),
        max_length=255,
        blank=True,
        default="",
    )
    # The company's registered address (έδρα) — the delivery address is
    # NOT the invoice address for most businesses. Copied from the
    # shipping fields at validation time when the buyer says they match.
    billing_street = models.CharField(
        _("Billing Street"), max_length=255, blank=True, default=""
    )
    billing_street_number = models.CharField(
        _("Billing Street Number"), max_length=50, blank=True, default=""
    )
    billing_city = models.CharField(
        _("Billing City"), max_length=100, blank=True, default=""
    )
    billing_zipcode = models.CharField(
        _("Billing Zipcode"), max_length=20, blank=True, default=""
    )
    # ── The invoice staff issue by hand in AADE's timologio app ──
    # The platform does not issue invoices (AADE decision Α.1128/2025
    # art. 1(2)); for a ``document_type=INVOICE`` order staff issue it in
    # timologio from the billing fields above and record here what AADE
    # registered, so the order shows the document that exists for it.
    timologio_invoice_mark = models.BigIntegerField(
        _("Invoice MARK (timologio)"),
        null=True,
        blank=True,
        help_text=_("MARK of the invoice issued in the timologio app."),
    )
    timologio_invoice_number = models.CharField(
        _("Invoice number (timologio)"),
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text=_("Series and number of the invoice issued in timologio."),
    )
    timologio_credit_mark = models.BigIntegerField(
        _("Credit invoice MARK (timologio)"),
        null=True,
        blank=True,
        help_text=_(
            "MARK of a credit invoice issued in timologio for this order."
        ),
    )
    timologio_credit_number = models.CharField(
        _("Credit invoice number (timologio)"),
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text=_("Series and number of that credit invoice."),
    )
    personal_data_erased_at = models.DateTimeField(
        _("Personal data erased at"),
        null=True,
        blank=True,
        help_text=_(
            "When the buyer's personal data was erased (GDPR). Carrier data "
            "that arrives later is erased too."
        ),
    )
    tracking_number = models.CharField(
        _("Tracking Number"), max_length=255, blank=True, default=""
    )
    shipping_carrier = models.CharField(
        _("Shipping Carrier"), max_length=255, blank=True, default=""
    )
    shipping_provider = models.ForeignKey(
        "shipping.ShippingProvider",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="orders",
        verbose_name=_("Shipping Provider"),
        help_text=_(
            "Carrier handling this order. Null for legacy rows where "
            "fulfilment is handled outside any registered provider."
        ),
    )
    shipping_kind = models.CharField(
        _("Shipping Kind"),
        max_length=32,
        choices=ShippingKind.choices,
        default=ShippingKind.HOME_DELIVERY,
        db_index=True,
        help_text=_("Generic fulfilment kind, independent of provider."),
    )
    estimated_delivery = models.DateField(
        _("Estimated Delivery"),
        null=True,
        blank=True,
        help_text=_(
            "Latest expected delivery date, fixed when the order was "
            "placed from the chosen shipping rate, the dispatch cutoff "
            "and business days. Null when the rate advertises no "
            "estimate. A promise made at checkout: later rate edits do "
            "not move it."
        ),
    )
    language_code = models.CharField(
        _("Language"),
        max_length=10,
        default=settings.LANGUAGE_CODE,
        help_text=_(
            "Language captured at order creation, used when rendering order emails."
        ),
    )
    # The terms the shopper accepted when the order was placed, frozen then
    # (``snapshot_placement_terms``) and never edited: not in a form, not in
    # a serializer. ``db_default`` as well as ``default``: migrations run
    # BEFORE the new image rolls, so the release still serving INSERTs
    # orders without this column.
    # A plain SmallIntegerField: the CHECK below (>= 14) is its only bound, so
    # migration 0121 adds the column without the scan an inline >= 0 CHECK
    # would run under the ADD COLUMN's lock.
    withdrawal_period_days = models.SmallIntegerField(
        _("Withdrawal period (days)"),
        default=withdrawal_period.LEGAL_WITHDRAWAL_DAYS,
        db_default=withdrawal_period.LEGAL_WITHDRAWAL_DAYS,
        editable=False,
        help_text=_(
            "Days after delivery the customer may withdraw from the order, "
            "fixed when it was placed from the store's return window. A "
            "later change of the return window does not move it."
        ),
    )

    # How the order was to be paid when it was placed (the pay way's
    # ``settlement`` then), frozen with the other placement terms. Staff can
    # re-point ``pay_way`` later (an unpaid online order switched to bank
    # transfer); the ad platforms were promised the purchase at the moment
    # that fits how the order was placed, so they read this, not the pay way
    # of the day (``placed_offline``). ``ONLINE`` is also what an order with
    # no pay way gets, and what the release still serving writes.
    placed_settlement = models.CharField(
        _("Settlement when placed"),
        max_length=32,
        choices=PaySettlement.choices,
        default=PaySettlement.ONLINE,
        db_default=PaySettlement.ONLINE,
        editable=False,
        help_text=_(
            "How the money was to change hands when the order was placed, "
            "fixed then. Switching the order to another payment method "
            "later does not move it."
        ),
    )

    # The terms of use the order was last placed under, set by
    # ``OrderLegalAcceptanceService.record`` at every placement, a resumed
    # checkout's included: the acceptance rows keep every text the buyer
    # accepted, and a row is reused when the same text comes back (English,
    # Greek, then English again), so their times cannot tell which one the
    # order was finally placed under. No index: nothing looks orders up by
    # it, and a version is never deleted (its acceptances protect it).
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
            "The version of the store's terms of use the order was last "
            "placed under. Empty for an order that recorded none."
        ),
    )

    objects: OrderManager = OrderManager()

    #: The columns whose change ``save()`` and the ``post_save`` handler act
    #: on (a transition, a payment, a tracking number, another way to pay).
    #: ``_original_<name>`` is what the row was read or written with, and is
    #: missing while the column is deferred.
    TRACKED_FIELDS: ClassVar[tuple[str, ...]] = (
        "status",
        "payment_status",
        "tracking_number",
        "shipping_carrier",
        "pay_way_id",
    )
    _original_status: str
    _original_payment_status: str
    items: RelatedManager[OrderItem]
    vat_lines: RelatedManager[OrderVatLine]
    payment_transactions: RelatedManager[PaymentTransaction]
    credit_documents: RelatedManager[RetailCredit]
    receipts: RelatedManager[Invoice]
    withdrawals: RelatedManager[OrderWithdrawal]
    promotion_redemptions: RelatedManager[PromotionRedemption]
    attribution: OrderAttribution
    legal_acceptances: RelatedManager[OrderLegalAcceptance]

    def snapshot_placement_terms(self) -> None:
        """Freeze the terms this order is placed under: the withdrawal
        period (``core.withdrawal_period``) as the store states it now, the
        one ``GET /settings/public`` gives the storefront to state before
        the order, and the settlement of its pay way
        (an order with no pay way keeps the field's ``ONLINE``).

        ``save`` calls it for a row being inserted; a writer that skips
        ``save`` (``bulk_create``) calls it itself.
        """
        self.withdrawal_period_days = withdrawal_period.withdrawal_period_days(
            int(store_settings.store_setting("RETURN_WINDOW_DAYS"))
        )
        if self.pay_way_id is not None:
            self.placed_settlement = self.pay_way.settlement

    @property
    def offline_payment_id(self) -> str:
        """The ``payment_id`` of an order no provider takes the money of."""
        return f"offline_{self.uuid}"

    @property
    def placed_offline(self) -> bool:
        """The order was placed to be settled outside an online checkout
        payment: cash on delivery, a carrier-collected payment or a bank
        transfer (every ``PaySettlement`` but ``ONLINE``).

        Decides when the ad platforms hear of its purchase: at
        ``order_created`` when it is true (the success page reports it then,
        and ``order_paid`` arrives days later with the courier's remittance
        or staff's confirmation), at ``order_paid`` when it is not. Read
        from what the order was placed under, never from its current
        ``pay_way``.
        """
        return PaySettlement(self.placed_settlement) != PaySettlement.ONLINE

    @property
    def is_first_order(self) -> bool:
        """Whether this is the customer's first order with the store.

        Feeds Google Ads' ``new_customer`` conversion parameter, which
        Google asks to be "calculated dynamically" — a hardcoded value
        skews new-customer acquisition reporting for every campaign.

        An account's order counts the account's earlier orders and, once
        the account proved its own address (``UserAccount.has_proven``), the
        guest orders of that address, so a shopper who bought as a guest and
        then signs in is not new. A guest's order counts the guest orders of
        its email. An address that was only typed on an order never brings
        in another person's history: whoever places an order reads this flag.
        Canceled orders do not count: a checkout that never completed is not
        a prior purchase. The only reader is the order detail on the success
        page.
        """
        if self.user is None:
            theirs = Q(user__isnull=True, email__same_mailbox=self.email)
        else:
            theirs = Q(user=self.user)
            if self.user.has_proven(self.user.email):
                theirs |= Q(
                    user__isnull=True, email__same_mailbox=self.user.email
                )
        return not (
            Order.objects.filter(theirs)
            .exclude(pk=self.pk)
            .exclude(status=OrderStatus.CANCELED)
            .filter(created_at__lt=self.created_at)
            .exists()
        )

    class Meta(TypedModelMeta):
        default_permissions = ("add", "change", "view")
        verbose_name = _("Order")
        verbose_name_plural = _("Orders")
        ordering = ["-created_at"]
        # Store ADMIN and OWNER only (``tenant.auth_backends`` grants a
        # custom permission to the roles that get the full action set):
        # the store's takings are not the day-to-day operations STAFF run.
        permissions = [
            ("view_turnover_report", _("Can view the monthly turnover report")),
            # Store OWNER only (``tenant.role_scopes.OWNER_ONLY_PERMISSIONS``):
            # what the store earns after its costs is the owner's figure.
            ("view_profit_report", _("Can view the profit report")),
        ]
        indexes = [
            # Declaring ``indexes`` REPLACES the abstract parents' list
            # rather than extending it, so an index a mixin declares
            # only reaches the tables that splat it back in.
            *TimeStampMixinModel.Meta.indexes,
            # MetaDataModel's ``metadata`` half, named to match what it
            # would have produced. It was missing entirely, which left
            # the Viva webhook's ``metadata__contains`` lookup — run on
            # every delivery, by a caller that retries hourly — as a
            # sequential scan of the whole orders table.
            #
            # Its ``private_metadata`` half is deliberately NOT taken:
            # no query in this codebase reads that column on an order
            # (``MetaDataFilterMixin``, which exposes the only lookup,
            # is not in OrderFilter's bases), and a GIN index still
            # costs a pending-list write on every order INSERT and
            # UPDATE. See tests/unit/core/test_abstract_model_indexes.py.
            GinIndex(fields=["metadata"], name="order_meta_ix"),
            BTreeIndex(fields=["status"], name="order_status_ix"),
            BTreeIndex(fields=["document_type"], name="order_doc_type_ix"),
            BTreeIndex(fields=["shipped_at"], name="order_shipped_at_ix"),
            BTreeIndex(
                fields=["status_updated_at"], name="order_status_upd_ix"
            ),
            BTreeIndex(
                fields=["payment_status"], name="order_payment_status_ix"
            ),
            BTreeIndex(fields=["user"], name="order_user_ix"),
            BTreeIndex(fields=["pay_way"], name="order_pay_way_ix"),
            BTreeIndex(fields=["country"], name="order_country_ix"),
            BTreeIndex(fields=["region"], name="order_region_ix"),
            BTreeIndex(fields=["user", "status"], name="order_user_status_ix"),
            BTreeIndex(
                fields=["user", "-created_at"],
                name="order_user_created_ix",
            ),
            BTreeIndex(
                fields=["status", "payment_status"],
                name="order_status_payment_ix",
            ),
            BTreeIndex(
                fields=["payment_status", "-created_at"],
                name="order_paystatus_created_ix",
            ),
            BTreeIndex(
                fields=["status", "-created_at"],
                name="order_status_created_ix",
            ),
            BTreeIndex(
                fields=["tracking_number"], name="order_tracking_num_ix"
            ),
            BTreeIndex(fields=["payment_id"], name="order_payment_id_ix"),
            GinIndex(
                name="order_name_search_ix",
                fields=["first_name", "last_name"],
                opclasses=["gin_trgm_ops"] * 2,
            ),
            GinIndex(
                name="order_email_search_ix",
                fields=["email"],
                opclasses=["gin_trgm_ops"],
            ),
            GinIndex(
                name="order_address_street_ix",
                fields=["street"],
                opclasses=["gin_trgm_ops"],
            ),
        ]
        constraints = [
            # One order per provider payment. Every webhook resolves its
            # order with ``.filter(payment_id=...).first()``, so a second
            # order on the same intent would never be paid, would hold
            # its stock until the stuck-order sweep, and would email the
            # shopper. "No payment id yet" is spelled both "" and NULL
            # and must stay repeatable, hence the condition.
            models.UniqueConstraint(
                fields=["payment_id"],
                condition=(
                    models.Q(payment_id__isnull=False)
                    & ~models.Q(payment_id="")
                ),
                name=PAYMENT_ID_UNIQUE_CONSTRAINT,
            ),
            # One order per agent checkout: order creation looks the
            # checkout up and answers a repeat with its order, and this
            # index rejects the insert of a second one that raced it.
            # Orders not placed through the gateway carry NULL.
            models.UniqueConstraint(
                fields=["agent_checkout"],
                condition=models.Q(agent_checkout__isnull=False),
                name=AGENT_CHECKOUT_UNIQUE_CONSTRAINT,
            ),
            # A store may lengthen the withdrawal period, never shorten it
            # below the law's.
            models.CheckConstraint(
                condition=models.Q(
                    withdrawal_period_days__gte=withdrawal_period.LEGAL_WITHDRAWAL_DAYS
                ),
                name=WITHDRAWAL_PERIOD_CHECK_CONSTRAINT,
            ),
        ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._note_stored(self.TRACKED_FIELDS)

    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: models.QuerySet | None = None,
    ) -> None:
        named = None if fields is None else list(fields)
        super().refresh_from_db(using, named, from_queryset)
        # Django loads a deferred field through here as well, by its name.
        self._note_stored(self.tracked_in(named))

    @classmethod
    def tracked_in(cls, names: Iterable[str] | None) -> set[str]:
        """Which of the tracked columns *names* names, by the field's name or
        the column's; ``None`` names every one."""
        if names is None:
            return set(cls.TRACKED_FIELDS)
        return {
            getattr(cls._meta.get_field(name), "attname", name)
            for name in names
        } & set(cls.TRACKED_FIELDS)

    def _note_stored(self, names: Iterable[str]) -> None:
        """Remember the tracked values the row was read or written with.

        ``__dict__``: reading a deferred field would load it, through another
        ``Order`` with every other field deferred, without end. It is noted
        when it loads.
        """
        for name in names:
            if name in self.__dict__:
                setattr(self, f"_original_{name}", self.__dict__[name])

    def _note_unread(self) -> None:
        """Read the stored value of each tracked field that this instance was
        given without having read it, or its change would pass unseen."""
        unread = [
            name
            for name in self.TRACKED_FIELDS
            if name in self.__dict__ and not hasattr(self, f"_original_{name}")
        ]
        if unread:
            stored = (
                type(self)
                ._base_manager.filter(pk=self.pk)
                .values(*unread)
                .first()
            )
            for name, value in (stored or {}).items():
                setattr(self, f"_original_{name}", value)

    def __str__(self) -> str:
        return gettext("Order %(id)s - %(first_name)s %(last_name)s") % {
            "id": self.id,
            "first_name": self.first_name,
            "last_name": self.last_name,
        }

    def delete(self, using=None, keep_parents=False):
        raise OrderDeletionError

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            self._note_unread()
            if "updated_at" not in self.__dict__:
                # Django writes only the columns that were loaded.
                self.updated_at = timezone.now()
        # What this save writes: a change that stays in memory is no change of
        # the row, and is told by the save that writes it.
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"])
        written = self.tracked_in(kwargs.get("update_fields"))
        status_changed = bool(
            self.pk
            and "status" in written
            and hasattr(self, "_original_status")
            and self.status != self._original_status
        )
        if status_changed:
            self.status_updated_at = timezone.now()
        # The first time the order is in a dispatched status, whatever the
        # path that put it there (the service, the admin form, a carrier
        # event, a script): the one save they all share.
        shipped_stamped = (
            self.shipped_at is None
            and self.status in DISPATCHED_STATUSES
            and (status_changed or self._state.adding)
        )
        if shipped_stamped:
            self.shipped_at = self.status_updated_at or timezone.now()
        # An order that leaves unpaid owes nothing any more, so its
        # financial state is final too. Decided HERE, in the one save
        # every cancel path shares (the service, the admin form, a
        # script), rather than in the cancel cascade: a second save
        # from inside ``post_save`` runs while ``_original_status``
        # still holds the old status and re-fires the whole status
        # transition — emails included. 78 canceled orders on tenant
        # #1 read "Pending" forever before this (2026-09-18).
        #
        # RETURNED closes the same way. A parcel the customer refused
        # or never collected comes back with the cash still uncollected,
        # so the order owes nothing either; its only other exit,
        # REFUNDED, is for money that actually moved. 34 returned COD
        # orders on tenant #1 read "Pending" forever before this
        # (2026-09-20).
        payment_settled = (
            status_changed
            and self.status in PAYMENT_CLOSING_STATUSES
            and self.settle_unpaid_payment()
        )
        if payment_settled:
            self.closed_unpaid_at = self.status_updated_at
        # The first time the payment went through, whatever the path that says
        # so. Money that an order closed unpaid received is owed back, and no
        # payment of it: its status says what became of that money. An order
        # from before the column that moves from one such state to another gets
        # none: that is not the moment it was paid.
        paid_stamped = (
            "payment_status" in written
            and self.payment_status in CHARGED_PAYMENT_STATUSES
            and (
                self._state.adding
                or self._original_payment_status not in CHARGED_PAYMENT_STATUSES
            )
            and self.closed_unpaid_at is None
            and self.paid_at is None
        )
        if paid_stamped:
            self.paid_at = timezone.now()

        if (
            not self.email
            and self.user_id is not None
            and hasattr(self, "user")
            and self.user is not None
        ):
            self.email = self.user.email

        pay_way_key_changed = self._snapshot_pay_way_key(written)
        if self._state.adding:
            self.snapshot_placement_terms()

        # Django writes an ``auto_now`` column only when it appears in
        # ``update_fields``, so every partial save left ``updated_at``
        # holding the creation timestamp. Production order 264 ran
        # PENDING -> PROCESSING -> SHIPPED across two days and still
        # reported ``updated_at`` equal to its ``created_at``.
        #
        # That is not cosmetic. ``updated_at`` is a documented API filter
        # (src/order/filters.py exposes gte/lte/date), so "orders changed
        # since X" silently omitted every status change. Worse,
        # ``auto_cancel_stuck_pending_orders`` selects the FAILED-payment
        # bucket with ``updated_at__lt=now - GRACE``, intending a retry
        # window measured from the failure; measured from creation
        # instead, any payment failing more than GRACE after checkout was
        # cancellable on the very next run, with no grace at all.
        #
        # Fixed here rather than at ~35 call sites so it cannot be missed
        # again — src/order/inventory/stock.py and the shipping services already
        # pass "updated_at" by hand, which is the convention Order's own saves
        # simply never followed. ``status_updated_at`` gets the same
        # treatment: this method ASSIGNS it above, and a caller passing
        # update_fields=["status"] would otherwise drop that write while
        # ``_original_status`` below still consumed the transition, and
        # ``pay_way_key`` the same again.
        fields = kwargs.get("update_fields")
        if fields is not None:
            fields.add("updated_at")
            if status_changed:
                fields.add("status_updated_at")
            if shipped_stamped:
                fields.add("shipped_at")
            if paid_stamped:
                fields.add("paid_at")
            if payment_settled:
                fields |= {"payment_status", "closed_unpaid_at"}
            if pay_way_key_changed:
                fields.add("pay_way_key")

        super().save(*args, **kwargs)
        self._note_stored(self.tracked_in(kwargs.get("update_fields")))

    def settle_unpaid_payment(self) -> bool:
        """Settle the financial state of an order that closes unpaid.

        PENDING / PROCESSING / FAILED become CANCELED. A settled state
        (COMPLETED, REFUNDED, PARTIALLY_REFUNDED, CANCELED) is never
        touched — a paid order moves to REFUNDED through the refund,
        and the webhook guards rely on settled states staying put.
        In-memory only; ``save()`` calls it on the CANCELED and RETURNED
        transitions (``PAYMENT_CLOSING_STATUSES``). Returns True when it
        changed something.
        """
        if self.payment_status in SETTLED_PAYMENT_STATUSES:
            return False
        self.payment_status = PaymentStatus.CANCELED
        return True

    def _snapshot_pay_way_key(self, written: set[str]) -> bool:
        """Freeze which payment method the shopper chose.

        Done here, not at the order-creation call sites, because there
        are several of them (cart checkout, the agent/UCP surface,
        reorder) and a new one must not be able to forget. Same reason
        ``updated_at`` is handled in this method rather than at ~35
        call sites.

        Written when the snapshot is empty or the pay way genuinely
        changed — an operator re-pointing an order's ``pay_way`` in the
        admin means the label should follow. Never rewritten otherwise,
        so a later rename of the PayWay row (``pay_way`` migration 0022
        renamed one) cannot retroactively change what a historical
        order says the customer picked.

        Returns True when the value changed, so ``save()`` can add the
        column to a partial ``update_fields`` — without that, every
        partial save would silently drop the write.
        """
        if self.pay_way_id is None:
            return False

        pay_way_changed = self.pay_way_id != getattr(
            self, "_original_pay_way_id", None
        )
        if pay_way_changed and "pay_way_id" not in written:
            return False
        if self.pay_way_key and not pay_way_changed:
            return False

        # ``self.pay_way`` is already loaded on every read path
        # (``for_list``/``for_detail`` select_related it) and costs one
        # query on a write path that only set ``pay_way_id``.
        pay_way = self.pay_way
        key = pay_way.key
        if key == self.pay_way_key:
            return False

        self.pay_way_key = key
        return True

    def clean(self) -> None:
        # The rules of an order that is already placed come first and the
        # field rules below add to them, never replace them: a locked field
        # keeps its reason when it was also cleared.
        errors: dict[str, list] = edit_rules.model_errors(self)

        if self.email:
            try:
                validate_email(self.email)
            except ValidationError:
                errors.setdefault("email", []).append(
                    _("Enter a valid email address.")
                )

        if not self.zipcode:
            errors.setdefault("zipcode", []).append(_("Zipcode is required."))

        # Each under its own field, so a form shows it on that input (a key
        # that is no field makes ``ModelForm.add_error`` raise: a 500 in the
        # admin). A pickup point's street line may name no number
        # (``OrderCreateFromCartSerializer._deliver_to_pickup_point``).
        required_address_fields = ["street", "city"]
        if self.shipping_kind != ShippingKind.PICKUP_POINT:
            required_address_fields.append("street_number")
        for field in required_address_fields:
            if not getattr(self, field):
                model_field = self._meta.get_field(field)
                assert isinstance(model_field, models.Field)
                errors.setdefault(field, []).append(
                    ValidationError(
                        model_field.error_messages["blank"],
                        code="blank",
                    )
                )

        if not errors:
            # Postcode format + street/number mix-ups, only for an
            # address that is being entered or changed.
            errors.update(address_rules.model_address_errors(self))

        errors.update(self._payment_consistency_errors())

        if errors:
            raise ValidationError(errors)

    def _payment_consistency_errors(self) -> dict[str, list]:
        """A COMPLETED payment with nothing due must be fully covered.

        ``amount_due`` is legitimately 0.00 on a COMPLETED order only
        when deductions — promotion, loyalty redemption, gift card —
        cover the whole total (see ``is_paid``); ``calculate_order_total_
        amount`` is exactly that remainder. Anything else is a payment
        booked on an order whose amount due was never set (the demo
        fixtures that produced eight such rows no longer go through
        ``save`` at all). Model validation refuses to save such a row,
        whatever the save changes; the admin shows both fields read-only
        (``OrderAdmin.readonly_fields``), so the error is the order's, not
        a field's.

        Not a ``CheckConstraint``: the total is a sum over the order's
        lines, which a row constraint cannot see. An unsaved order has
        no lines to total, so it is not judged.
        """
        if self.payment_status != PaymentStatus.COMPLETED or self.pk is None:
            return {}
        if self.amount_due.amount > 0:
            return {}
        if self.calculate_order_total_amount().amount == 0:
            return {}
        # Not under ``amount_due``: a form error on a read-only field has no
        # input to land on (``ModelForm.add_error`` raises: a 500).
        return {
            NON_FIELD_ERRORS: [
                _(
                    "A completed payment needs an amount due, unless "
                    "discounts, loyalty points or gift cards cover the "
                    "whole order total."
                )
            ]
        }

    @property
    def total_price_items(self) -> Money:
        """
        Return the sum of (price * quantity) for all order items.

        Uses the ``items_total`` / ``items_currencies`` annotations from
        ``with_total_amounts()`` when available (set by ``for_list()`` and
        related querysets) to avoid extra DB queries. Falls back to an
        aggregation query only when they are absent (e.g. ad-hoc lookups).
        Either way the total carries the items' own currency, and lines in
        different currencies raise ``ValueError``.

        The annotation is a ``SUM`` over the items, so an order with none
        carries it as ``NULL``: presence of the key, not its value, says
        the queryset annotated it. Testing the value sent every item-less
        row of a list back to the fallback — one aggregate per row.
        """
        default_currency = getattr(settings, "DEFAULT_CURRENCY", "EUR")

        if "items_total" in self.__dict__:
            items_total = self.__dict__["items_total"]
            currencies = set(self.__dict__.get("items_currencies") or ())
        else:
            items_total = self.items.aggregate(
                total=Sum(F("price") * F("quantity"))
            )["total"]
            currencies = (
                set(
                    self.items.order_by()
                    .values_list("price_currency", flat=True)
                    .distinct()
                )
                if items_total is not None
                else set()
            )

        if items_total is None:
            # No lines: the order is in its shipping price's currency. A
            # zero ``Money`` is falsy, so presence is ``is not None``.
            if self.shipping_price is not None:
                return Money(0, self.shipping_price.currency)
            return Money(0, default_currency)

        # ``SUM`` ignores ``price_currency``, so a line in another
        # currency would be added in silently. Refuse it, as
        # ``total_price`` refuses items and extras that disagree.
        if len(currencies) > 1:
            raise ValueError(
                "Order items have different currencies: "
                + ", ".join(sorted(currencies))
            )
        currency = next(iter(currencies), None) or default_currency

        return Money(amount=items_total, currency=currency)

    @property
    def total_price_extra(self) -> Money:
        """
        Calculate total extra costs (shipping + payment method fee).

        Returns:
            Money: Sum of shipping_price and payment_method_fee

        Raises:
            ValueError: If shipping and payment fee have different currencies
        """
        extras = self.shipping_price

        if self.payment_method_fee and self.payment_method_fee.amount > 0:
            if self.shipping_price.currency != self.payment_method_fee.currency:
                raise ValueError(
                    f"Shipping and payment fee have different currencies: "
                    f"{self.shipping_price.currency} and {self.payment_method_fee.currency}"
                )
            extras = Money(
                self.shipping_price.amount + self.payment_method_fee.amount,
                self.shipping_price.currency,
            )

        return extras

    @property
    def customer_street_line(self) -> str:
        return address_rules.customer_street_line(
            self.street, self.street_number
        )

    @property
    def customer_billing_street_line(self) -> str:
        return address_rules.customer_street_line(
            self.billing_street, self.billing_street_number
        )

    @property
    def full_address(self) -> str:
        """The delivery address on one line: the street and its number, the
        address line 2 when there is one, then the postcode and the city
        ("Ερμού 12, 3ος όροφος, 10563 Αθήνα")."""
        place = f"{self.zipcode} {self.city}".strip()
        return ", ".join(
            part
            for part in (self.customer_street_line, self.address_line_2, place)
            if part
        )

    @property
    def customer_full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"

    @property
    def served_as_guest(self) -> bool:
        """Whether a shopper reaches this order with its uuid
        (:meth:`opens_for_guest`) rather than by signing in as its owner.

        A guest's order is, and so is every order of a store that signs no
        shopper in (``tenant.customer_accounts``): its account holders are
        served as guests, so the uuid is the only way back to their orders.
        The one rule both the order API's permissions and the storefront
        links to an order (``order.storefront_links``) follow.
        """

        return self.user_id is None or not customer_accounts_on()

    def opens_for_guest(self, request_uuid: object) -> bool:
        """Whether *request_uuid* opens this guest order.

        The uuid reads the customer's details without a login, so it is a key,
        and a key that lasts for ever outlives every place it has been seen. It
        works for ``settings.GUEST_ORDER_ACCESS_DAYS`` after the order, the time
        the emails that link to it (``order.storefront_links``) are sent in:
        paying, the confirmation, a delivery. Past it the store reads the order
        for them.
        """
        canonical = canonical_uuid(request_uuid)
        if canonical is None or str(self.uuid) != str(canonical):
            return False
        return self._within_guest_window()

    def opens_by_email(self, email: object) -> bool:
        """Whether *email* opens this order for a shopper tracking it by
        its number (``POST /order/lookup``).

        The number is no secret, so the email it was placed with is the
        key, and only for an order served as a guest's
        (:attr:`served_as_guest`): an account holder's order on a store
        with accounts is read signed in. It works for the window a guest's
        uuid does (:meth:`opens_for_guest`), compared as mailboxes are,
        ASCII case aside (``is_same_mailbox``).
        """
        if not (self.served_as_guest and is_same_mailbox(email, self.email)):
            return False
        return self._within_guest_window()

    def _within_guest_window(self) -> bool:
        return timezone.now() < self.created_at + timedelta(
            days=settings.GUEST_ORDER_ACCESS_DAYS
        )

    @property
    def is_paid(self) -> bool:
        """True when the order owes nothing.

        ``payment_status`` is the settlement authority — only
        ``mark_as_paid`` and the provider webhooks set it COMPLETED —
        and the whole test: a settled order can legitimately owe zero
        when deductions (gift card, 100% promotion, full loyalty
        redemption) cover the whole total. ``CheckoutService`` settles
        those without ever involving a provider, and ``amount_due`` is
        exactly 0.00 there, so a test on the amount would report the
        order unpaid forever, ``awaits_online_payment`` would stay True,
        and the checkout endpoints would open a zero-amount provider
        session for it.

        A COMPLETED order can only carry a zero ``amount_due`` in that
        case: ``mark_as_paid`` backfills the field from the order total
        whenever it is zero, so any order that owed money ends up
        positive.
        """
        return self.payment_status == PaymentStatus.COMPLETED

    @property
    def remaining_amount(self) -> Money:
        """What the customer still has to pay: ``amount_due`` until the
        payment is settled, nothing after.

        Read from ``payment_status``, never from the payment ledger: the
        ledger holds no row for an order settled without a provider (a
        payment staff recorded by hand, cash collected under a
        ``payment_method`` the ledger backfill does not key on, the demo
        seed), and such an order would read as unpaid.

        A settled status owes nothing, whichever it is
        (``SETTLED_PAYMENT_STATUSES``). A refund does not create an amount
        owed: PARTIALLY_REFUNDED and REFUNDED stay at zero. CANCELED owes
        nothing either: ``Order.save`` settles an order that closes unpaid
        to CANCELED (``PAYMENT_CLOSING_STATUSES``), because no payment
        will ever be collected for it.
        """
        if self.payment_status in SETTLED_PAYMENT_STATUSES:
            return Money(0, self.amount_due.currency)
        return self.amount_due

    @property
    def awaits_online_payment(self) -> bool:
        """True when the shopper still owes money through a hosted flow.

        Hosted providers (Viva, Stripe) mint the Order FIRST and only
        then redirect the shopper off-site to pay, so between those two
        moments the order exists but nothing has been charged. The cart
        must survive that window: clearing it at creation meant a
        shopper who abandoned the hosted page — or simply pressed Back —
        came back to an empty basket and a stranded PENDING order.
        Production data for the five months to 2026-08-08: 35 Viva
        orders ended CANCELED with payment still PENDING against 27
        COMPLETED, so the abandoned path was the common one.

        Cash-on-delivery is never "awaiting" — nothing is owed online,
        so those carts still clear the moment the order is placed.

        A settled payment (``SETTLED_PAYMENT_STATUSES``) awaits nothing,
        whichever it is: an order paid and then partly refunded still
        ships and gets its courier voucher. The one-row form of
        ``order.managers.order.awaiting_online_payment_q``.
        """
        pay_way = self.pay_way
        if (
            pay_way is None
            or PaySettlement(pay_way.settlement) != PaySettlement.ONLINE
        ):
            return False
        return self.payment_status not in SETTLED_PAYMENT_STATUSES

    @property
    def ships_nothing(self) -> bool:
        """True when no parcel is to leave for this order: it was canceled
        or refunded as an order, its payment went back whole (which leaves
        the order's own status where it was), or its online payment was
        canceled with nothing collected. The carriers refuse to create a
        shipment for it, and their admin buttons say why. The one-row form of
        ``order.managers.order.ships_nothing_q``."""
        if (
            self.status in ORDER_STATUSES_SHIPPING_NOTHING
            or self.payment_status == PaymentStatus.REFUNDED
        ):
            return True
        pay_way = self.pay_way
        return (
            pay_way is not None
            and PaySettlement(pay_way.settlement) == PaySettlement.ONLINE
            and self.payment_status == PaymentStatus.CANCELED
        )

    @property
    def can_be_canceled(self) -> bool:
        cancellable_statuses = [
            OrderStatus.PENDING,
            OrderStatus.PROCESSING,
        ]
        return self.status in cancellable_statuses

    @property
    def can_be_canceled_by_customer(self) -> bool:
        """Whether the customer's cancel button should be on offer.

        A customer cancel asks the courier to take the parcel back
        before the order changes (``OrderCancellation.cancel_order``), so on
        top of the status rule the offer ends once local data shows the
        courier would refuse: an ACS voucher already on an issued pickup
        list, a BoxNow parcel past ``NEW``. Read from local rows only —
        never a carrier call. Staff and system cancels are not bound by
        the courier, so they stay on :attr:`can_be_canceled`.
        """

        return self.can_be_canceled and ShippingService.can_cancel_shipment(
            self
        )

    @property
    def is_completed(self) -> bool:
        return self.status == OrderStatus.COMPLETED

    @property
    def is_canceled(self) -> bool:
        return self.status == OrderStatus.CANCELED

    @property
    def total_price(self) -> Money:
        items_total = self.total_price_items
        extras_total = self.total_price_extra

        if items_total.currency != extras_total.currency:
            raise ValueError(
                f"Items and extras have different currencies: {items_total.currency} and {extras_total.currency}"
            )

        return Money(
            items_total.amount + extras_total.amount, items_total.currency
        )

    @property
    def vat_total(self) -> Money:
        """The VAT the order charged: the sum of its ``OrderVatLine`` rows,
        written at checkout from the receipt's own VAT lines, in the order's
        currency. What GA4's ``purchase`` reports as ``tax``, from the
        browser and from the server alike. Read from the
        ``vat_total_amount`` annotation (``OrderQuerySet.with_vat_total``)
        when the order carries it."""
        if "vat_total_amount" in self.__dict__:
            amount = self.__dict__["vat_total_amount"]
        else:
            amount = sum(
                (line.vat for line in self.vat_lines.all()), Decimal(0)
            )
        return Money(amount, self.total_price_items.currency)

    @property
    def shipping_net(self) -> Money:
        """The shipping price without its VAT: the net of the order's
        ``SHIPPING`` VAT lines (zero when it has none), in the order's
        currency. What GA4's ``purchase`` reports as ``shipping``. Read from
        the ``shipping_net_amount`` annotation
        (``OrderQuerySet.with_shipping_net``) when the order carries it."""
        if "shipping_net_amount" in self.__dict__:
            amount = self.__dict__["shipping_net_amount"]
        else:
            amount = sum(
                (
                    line.net
                    for line in self.vat_lines.all()
                    if line.kind == ChargeKind.SHIPPING
                ),
                Decimal(0),
            )
        return Money(amount, self.total_price_items.currency)

    @property
    def grand_total(self) -> Money:
        """What the order totals to: line items and extras, less the
        promotion and loyalty discounts, never below zero.

        Gift cards are payment, not a discount, so they are not taken
        here: ``calculate_order_total_amount`` takes them off this figure.
        The pricing breakdown reads this property, so the figure shown
        and the figure charged are computed once.
        """
        total = self.total_price
        discounts = sum(
            (
                discount.amount
                for discount in (self.discount_amount, self.loyalty_discount)
                if discount and discount.amount > 0
            ),
            Decimal(0),
        )
        return Money(max(Decimal(0), total.amount - discounts), total.currency)

    def calculate_order_total_amount(self) -> Money:
        """What the customer actually owes: ``grand_total`` less the
        gift-card portion.

        This is the ONE amount the shopper is charged, the order-create
        verification compares against, and the payment webhooks check.
        The discount used to live only in ``amount_due`` while every
        charge site read the undiscounted ``total_price``: a shopper who
        spent 500 points for EUR 5 off a EUR 50 cart saw EUR 45 in the
        sidebar, had the points burnt, and was charged EUR 50 by both
        Stripe and Viva. Every charge site reads this method, and the
        webhook amount guard compares a capture with it.

        Kept separate from ``total_price`` so the discounts stay
        visible lines rather than being folded into the subtotal.
        """
        grand_total = self.grand_total
        if self.gift_card_amount and self.gift_card_amount.amount > 0:
            return Money(
                max(
                    Decimal(0),
                    grand_total.amount - self.gift_card_amount.amount,
                ),
                grand_total.currency,
            )
        return grand_total

    @property
    def invoice(self) -> Invoice | None:
        """The order's receipt in force (``InvoiceQuerySet.in_force``), or
        ``None``: from ``receipts`` when they are prefetched, else a query."""
        return next(
            (
                receipt
                for receipt in self.receipts.all()
                if receipt.superseded_at is None
            ),
            None,
        )

    def mark_as_paid(
        self,
        payment_id: str | None = None,
        payment_method: str | None = None,
    ) -> None:
        self.payment_status = PaymentStatus.COMPLETED
        if payment_id:
            self.payment_id = payment_id
        if payment_method:
            self.payment_method = payment_method

        if not self.amount_due:
            self.amount_due = self.calculate_order_total_amount()

        self.save(
            update_fields=[
                "payment_status",
                "payment_id",
                "payment_method",
                "amount_due",
                "amount_due_currency",
            ]
        )

    def add_tracking_info(
        self, tracking_number: str, shipping_carrier: str
    ) -> None:
        """Record the order's tracking as dispatched: the post-save handler
        sends ``order_shipment_dispatched`` for it even when the order
        already holds these values (a voucher number staff typed before
        the carrier held the parcel, which the carrier then records)."""
        self.tracking_number = tracking_number
        self.shipping_carrier = shipping_carrier
        self._tracking_recorded = True
        try:
            self.save(update_fields=["tracking_number", "shipping_carrier"])
        finally:
            del self._tracking_recorded

    @property
    def items_count(self) -> int:
        """
        Return the number of items in the order.

        Uses annotated value if available (from optimized queryset),
        otherwise queries the database.
        """
        if hasattr(self, "_items_count"):
            return cast(int, self._items_count) or 0
        return self.items.count()

    @property
    def total_quantity(self) -> int:
        """
        Return the total quantity of all items in the order.

        Uses annotated value if available (from optimized queryset),
        otherwise queries the database.
        """
        if hasattr(self, "_total_quantity"):
            return cast(int, self._total_quantity) or 0
        return self.items.aggregate(total=Sum("quantity"))["total"] or 0
