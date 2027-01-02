"""
Custom exception classes for the order service.

This module defines a hierarchy of exceptions for handling various error
conditions in the order and stock management system. These exceptions provide
clear, specific error types for different failure scenarios, replacing generic
ValueError usage.

Exception Hierarchy:
    OrderServiceError (base)
    ├── OrderDeletionError
    ├── StockError
    │   ├── InsufficientStockError
    │   └── StockReservationError
    ├── ProductNotFoundError
    ├── InvalidOrderDataError
    │   ├── CartNotReadyError
    │   ├── CartHasUnpaidOrderError
    │   ├── AgentCheckoutOrderedError
    │   ├── LoyaltyRedemptionError
    │   ├── ShippingAddressRefusedError
    │   ├── ShippingRefusedError
    │   └── ShippingPriceUnresolvedError
    ├── PayWayNotFoundError
    ├── PayWayUnavailableError
    ├── OrderTotalChangedError
    ├── OrderCartChangedError
    ├── OrderNotFoundError
    ├── InvalidStatusTransitionError
    ├── TrackingRefusedError
    ├── OrderCancellationError
    │   └── OrderNotCancelableError
    │   └── ParcelWithCourierError
    └── PaymentError
        ├── OrderNotPayableError
        ├── PaymentWindowExpiredError
        ├── PaymentMethodNotOnlineError
        ├── CheckoutSessionFailedError
        ├── OrderChangedDuringPaymentError
        ├── PaymentInProgressError
        │   └── PaymentUnreadableError
        ├── PaymentStatusUnavailableError
        │   └── ProviderTransactionUnknownError
        ├── PayWayNotChangedError
        └── WebhookVerificationError
"""

from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext as _

from order.enum.payment_start import PaymentRefusal
lazy from order.edit_rules import TrackingRefusal


class OrderServiceError(Exception):
    """
    Base exception for order service errors.

    All custom exceptions in the order service inherit from this base class,
    allowing for broad exception handling when needed while still maintaining
    specific exception types for detailed error handling.
    """


class OrderDeletionError(OrderServiceError):
    def __init__(self) -> None:
        super().__init__(_("An order is a tax record and cannot be deleted."))


class StockError(OrderServiceError):
    """
    Base exception for stock-related errors.

    Raised when operations involving product inventory fail. This includes
    insufficient stock, reservation failures, and other stock management issues.
    """


class InsufficientStockError(StockError):
    """
    Raised when product stock is insufficient for the requested operation.

    This exception is raised when attempting to create an order, reserve stock,
    or decrement stock when the available quantity is less than the requested
    quantity.

    Attributes:
        product_id (int): The ID of the product with insufficient stock
        available (int): The units that can be had, 0 when other carts hold
            more than the stock
        requested (int): The requested stock quantity

    Example:
        >>> raise InsufficientStockError(product_id=123, available=5, requested=10)
        InsufficientStockError: Product 123 has insufficient stock. Available: 5, Requested: 10
    """

    def __init__(self, product_id: int, available: int, requested: int):
        """
        Initialize InsufficientStockError with product and quantity details.

        Args:
            product_id: The ID of the product with insufficient stock
            available: The stock without what others hold, which is below
                zero when a count or an import lowered the stock under holds
            requested: The requested stock quantity
        """
        self.product_id = product_id
        self.available = max(0, available)
        self.requested = requested
        super().__init__(
            f"Product {product_id} has insufficient stock. "
            f"Available: {self.available}, Requested: {requested}"
        )


class CartStockUnavailableError(StockError):
    """
    Raised when a cart cannot hold stock for every one of its lines.

    Carries one ``InsufficientStockError`` per short line, so the caller can
    report all of them at once. Nothing was changed when it is raised: the
    cart keeps the holds it had.

    Attributes:
        shortfalls (list[InsufficientStockError]): One entry per short line
    """

    def __init__(self, shortfalls: list[InsufficientStockError]):
        """Keep the per-line shortfalls and name the products in the message."""
        self.shortfalls = shortfalls
        super().__init__(
            "Insufficient stock for products: "
            + ", ".join(str(e.product_id) for e in shortfalls)
        )


class StockReservationError(StockError):
    """
    Raised when stock reservation fails.

    This exception is raised when attempting to create, release, or convert
    a stock reservation and the operation fails for reasons other than
    insufficient stock (e.g., reservation not found, already consumed).

    Attributes:
        message (str): Detailed error message
        reservation_id (int, optional): The ID of the reservation that failed
    """

    def __init__(self, message: str, reservation_id: int | None = None):
        """
        Initialize StockReservationError with error details.

        Args:
            message: Detailed error message
            reservation_id: Optional ID of the reservation that failed
        """
        self.reservation_id = reservation_id
        super().__init__(message)


class ProductNotFoundError(OrderServiceError):
    """
    Raised when a product doesn't exist.

    This exception is raised when attempting to perform operations on a product
    that cannot be found in the database.

    Attributes:
        product_id (int): The ID of the product that was not found
    """

    def __init__(self, product_id: int):
        """
        Initialize ProductNotFoundError with product ID.

        Args:
            product_id: The ID of the product that was not found
        """
        self.product_id = product_id
        super().__init__(f"Product with ID {product_id} not found")


class InvalidOrderDataError(OrderServiceError):
    """
    Raised when order data validation fails.

    This exception is raised when order creation or modification fails due to
    invalid data, such as missing required fields, invalid addresses, price
    mismatches, or other validation failures.

    Attributes:
        message (str): Detailed error message
        field_errors (dict, optional): Field-specific validation errors
    """

    def __init__(self, message: str, field_errors: dict | None = None):
        """
        Initialize InvalidOrderDataError with validation details.

        Args:
            message: Detailed error message
            field_errors: Optional dictionary of field-specific errors
        """
        self.field_errors = field_errors or {}
        super().__init__(message)


class CartNotReadyError(InvalidOrderDataError):
    """Raised when a cart fails ``CheckoutValidation.validate_cart_for_checkout``.

    Carries the per-item messages and whether any of them is a stock
    shortfall, so the API answers with a stable ``error.type``
    (``insufficient_stock`` or ``cart_invalid``) rather than leaving a
    client to match message text — which is in the request's language.

    A subclass of ``InvalidOrderDataError`` so every caller that already
    treats a failed cart as invalid order data keeps doing so.

    Attributes:
        errors (list[str]): The validation messages, one per problem
        insufficient_stock (bool): Whether any problem is a stock shortfall
    """

    def __init__(self, errors: list[str], *, insufficient_stock: bool):
        self.errors = [str(error) for error in errors]
        self.insufficient_stock = insufficient_stock
        super().__init__(
            "Cart validation failed: {errors}".format(
                errors=", ".join(self.errors)
            )
        )

    @classmethod
    def from_validation(cls, result: dict) -> CartNotReadyError:
        return cls(
            result.get("errors", []),
            insufficient_stock=bool(result.get("insufficient_stock")),
        )


class CartHasUnpaidOrderError(InvalidOrderDataError):
    """Raised when the agent gateway orders from a cart whose earlier
    order still awaits its online payment.

    Nothing was created. The message names no order: an order's uuid opens
    a guest order, and the caller may hold only the cart's id. The API
    answers it with the code ``cart_has_unpaid_order``.

    A subclass of ``InvalidOrderDataError`` so order creation passes it on
    as it passes its other refusals.

    Its own message is for logs. The sentence a client reads is the
    view's, as for the view's other cart refusals: what a caught
    exception carries is never sent to a client.
    """

    def __init__(self) -> None:
        super().__init__("an order of this cart awaits its online payment")


class AgentCheckoutOrderedError(InvalidOrderDataError):
    """Raised when an order's insert meets ``order_agent_checkout_unique``:
    another call of the same agent checkout committed its order first.

    Nothing was created. Order creation answers with that checkout's order
    (``OrderViewSet.create``). A subclass of ``InvalidOrderDataError`` so
    order creation passes it on as it passes its other refusals; its
    message is for logs.
    """

    def __init__(self, agent_checkout: UUID) -> None:
        self.agent_checkout = agent_checkout
        super().__init__(
            f"agent checkout {agent_checkout} placed its order meanwhile"
        )


class UnpaidOrderLimitError(InvalidOrderDataError):
    """Raised when a customer already has ``limit`` online-payment orders
    waiting for their payment (``ORDER_MAX_UNPAID_ONLINE_ORDERS``).

    Nothing was created. The API answers it with the code
    ``unpaid_order_limit`` on ``pay_way_id``: the customer pays for or
    cancels one of them, or chooses an offline method.

    A subclass of ``InvalidOrderDataError`` so order creation passes it on
    as it passes its other refusals. Its own message is for logs; the
    sentence a client reads is the view's.
    """

    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(
            f"the customer already has {limit} orders awaiting an online "
            "payment"
        )


class LoyaltyRedemptionError(InvalidOrderDataError):
    """Raised when the loyalty points a checkout asks to redeem cannot
    be redeemed (the program is off, the balance is short, the discount
    is more than the products).

    The shopper was shown the discount, so it is never dropped: the
    quote or the order is refused instead.

    A subclass of ``InvalidOrderDataError`` so order creation passes it
    on as it passes its other refusals, with the program's message under
    ``loyalty_points_to_redeem``. The cart endpoints answer it with
    ``code``.

    Attributes:
        reason (str): The loyalty program's own message, in the
            request's language.
        code (str): The program's code for the refusal
            (``loyalty_redemption_too_small``), else ``DEFAULT_CODE``.
    """

    DEFAULT_CODE = "loyalty_redemption_invalid"

    def __init__(self, reason: str, code: str | None = None):
        self.reason = reason
        self.code = code or self.DEFAULT_CODE
        super().__init__(
            _("Loyalty redemption cannot be applied: {reason}").format(
                reason=reason
            ),
            field_errors={"loyalty_points_to_redeem": [reason]},
        )


class ShippingAddressRefusedError(InvalidOrderDataError):
    """Raised when ``CheckoutValidation.validate_shipping_address`` refuses
    the delivery address or shipping availability.

    A subclass of ``InvalidOrderDataError`` so callers that treat a
    failed address as invalid order data keep working, while
    ``OrderViewSet.create`` maps both the view's pre-check and the
    locked re-check inside ``create_order_from_cart`` to the same 400
    ``invalid_shipping_address`` validation response.

    Attributes:
        field_errors (dict[str, list[str]]): Field-keyed validation
            messages from Django's ``ValidationError``.
        code (str): Stable API error code (``invalid_shipping_address``).
    """

    CODE = "invalid_shipping_address"

    def __init__(self, field_errors: dict[str, list[str]]) -> None:
        self.code = self.CODE
        super().__init__(
            f"Invalid shipping address: {', '.join(sorted(field_errors))}",
            field_errors=field_errors,
        )

    @classmethod
    def from_validation_error(
        cls, error: DjangoValidationError
    ) -> ShippingAddressRefusedError:
        """Build from the field-keyed ``ValidationError`` that
        ``validate_shipping_address`` raises."""
        return cls(
            {
                field: [str(msg) for msg in messages]
                for field, messages in error.message_dict.items()
            }
        )


class ShippingRefusedError(InvalidOrderDataError):
    """Raised when the chosen delivery cannot be priced for the cart: the
    store does not ship that way to the country, the cart is too heavy,
    or it does not fit the carrier's parcels.

    A subclass of ``InvalidOrderDataError`` that carries the sentence
    under ``shipping_provider_code``, so order creation and the payment
    intent answer it as they answer their other refusals.
    ``POST /cart/quote`` answers it with ``reason`` as its code.

    Attributes:
        reason (str): A ``shipping.enum.ShippingRefusal`` value.
        message (str): The sentence, in the request's language.
    """

    def __init__(self, reason: str, message: str):
        self.reason = reason
        self.message = message
        super().__init__(
            message, field_errors={"shipping_provider_code": [message]}
        )


class PickupPointUnfitError(InvalidOrderDataError):
    """Raised when the chosen pickup point cannot be confirmed to take the
    cart's parcel (``shipping.exceptions.PickupPointUnfit``). Answered as
    the field error ``code`` (``pickup_point_too_small``,
    ``pickup_point_size_unknown``) on the carrier's location field."""

    def __init__(self, field: str, message: str, code: str):
        self.field = field
        self.message = message
        self.code = code
        super().__init__(message, field_errors={field: [message]})


class ShippingPriceUnresolvedError(InvalidOrderDataError):
    """Raised by the locked quote of order creation when the carrier's
    live price for the delivery was not resolved before the locks were
    taken, or was resolved for another parcel (the cart changed in
    between).

    Under its locks order creation never asks a carrier, so it cannot
    price the delivery: the creation rolls back, and its caller prices
    the cart again with nothing locked and answers ``total_changed``
    with that quote (``CheckoutValidation._refuse_unpriced``).

    A subclass of ``InvalidOrderDataError`` so the locked half passes it
    on as it passes its other refusals.
    """

    def __init__(self) -> None:
        super().__init__(
            "the carrier's live price was not resolved before the locks"
        )


class PayWayNotFoundError(OrderServiceError):
    """
    Raised when a call names a pay way that does not exist.

    Not an ``InvalidOrderDataError``: order creation maps that class to
    ``invalid_order_data``, and this one has a code of its own
    (``pay_way_not_found``) that each caller answers in its own shape.

    Attributes:
        pay_way_id (int): The id the call named
    """

    def __init__(self, pay_way_id: int):
        self.pay_way_id = pay_way_id
        super().__init__(f"Payment method with ID {pay_way_id} not found")


class PayWayUnavailableError(OrderServiceError):
    """
    Raised when a pay way is not one the store can use here: switched
    off, through a provider the store holds no credentials for, or
    excluded for the delivery (``PayWayQuote.offered_pay_ways``),
    or, for an order already placed, one whose provider the store can no
    longer charge with.

    Not an ``InvalidOrderDataError``, for the reason of
    ``PayWayNotFoundError``.

    Attributes:
        pay_way_id (int | None): The pay way that was refused
    """

    def __init__(self, pay_way_id: int | None):
        self.pay_way_id = pay_way_id
        super().__init__(f"Payment method {pay_way_id} is not available")


class OrderTotalChangedError(OrderServiceError):
    """Raised when order creation computes a total other than the one the
    client says it showed the buyer (``expectedTotal``).

    Nothing was created. The API answers it 409 with the quote the order
    would have been created at, so the client can show the new total and
    ask again.

    Attributes:
        quote (CheckoutQuote): What checkout charges for the cart now.
    """

    def __init__(self, quote):
        self.quote = quote
        super().__init__("the order total is not the total the client expected")


class OrderCartChangedError(OrderServiceError):
    """Raised when the order would be made of something other than what
    the client says it showed the buyer: the quote's ``cart_digest`` is
    not the one the request carried (``expectedCartDigest``).

    Nothing was created. The API answers it 409 with the quote the order
    would have been created at, as for ``OrderTotalChangedError``.

    Attributes:
        quote (CheckoutQuote): What checkout charges for the cart now.
    """

    def __init__(self, quote):
        self.quote = quote
        super().__init__("the cart is not the cart the client was quoted")


class InvalidCouponError(OrderServiceError):
    """
    Raised when a coupon attached to the cart is refused at order
    creation time.

    The cart preview and the order-create evaluation normally agree,
    but state can change in between (usage limit exhausted, schedule
    window ended, first-order check resolving against the checkout
    email). Aborting with a typed error is the honest behaviour —
    silently charging the undiscounted total is exactly the bug class
    ``calculate_order_total_amount`` exists to prevent.

    Attributes:
        code (str): The refused coupon code.
        reason (str): Machine-readable rejection reason
            (ACP discount-extension vocabulary).
    """

    def __init__(self, code: str, reason: str):
        self.code = code
        self.reason = reason
        super().__init__(f"Coupon {code} refused: {reason}")


class InvalidGiftCardError(OrderServiceError):
    """
    Raised when a gift card supplied at order creation cannot be
    redeemed (unknown code, disabled/expired/empty card, too many
    cards, or insufficient coverage for a no-provider checkout).

    Attributes:
        reason (str): Machine-readable reason (gift_card_* vocabulary).
        message (str): The sentence a client may show.
    """

    def __init__(self, reason: str, message: str):
        self.reason = reason
        self.message = message
        super().__init__(message)


class OrderNotFoundError(OrderServiceError):
    """
    Raised when an order doesn't exist.

    This exception is raised when attempting to perform operations on an order
    that cannot be found in the database.

    Attributes:
        order_id (int | str): The ID or UUID of the order that was not found
    """

    def __init__(self, order_id: int | str):
        """
        Initialize OrderNotFoundError with order ID.

        Args:
            order_id: The ID or UUID of the order that was not found
        """
        self.order_id = order_id
        super().__init__(f"Order with ID {order_id} not found")


class InvalidStatusTransitionError(OrderServiceError):
    """
    Raised when an order status transition is invalid.

    This exception is raised when attempting to change an order's status to
    a state that is not allowed from the current state according to the
    order state machine.

    Attributes:
        current_status (str): The current order status
        new_status (str): The attempted new status
        allowed (list[str]): List of allowed status transitions from current state

    Example:
        >>> raise InvalidStatusTransitionError(
        ...     current_status='SHIPPED',
        ...     new_status='PROCESSING',
        ...     allowed=['DELIVERED', 'RETURNED']
        ... )
        InvalidStatusTransitionError: Cannot transition from SHIPPED to PROCESSING.
        Allowed transitions: DELIVERED, RETURNED
    """

    def __init__(
        self, current_status: str, new_status: str, allowed: list[str]
    ):
        """
        Initialize InvalidStatusTransitionError with transition details.

        Args:
            current_status: The current order status
            new_status: The attempted new status
            allowed: List of allowed status transitions from current state
        """
        self.current_status = current_status
        self.new_status = new_status
        self.allowed = allowed
        super().__init__(
            f"Cannot transition from {current_status} to {new_status}. "
            f"Allowed transitions: {', '.join(allowed)}"
        )


class TrackingRefusedError(OrderServiceError):
    """The tracking number given for an order is not written on it, for the
    reason *refusal* names (``order.edit_rules.tracking_refusal``)."""

    def __init__(self, refusal: TrackingRefusal):
        self.refusal = refusal
        super().__init__(f"{refusal.code}: {refusal.message}")


class OrderCancellationError(OrderServiceError):
    """
    Raised when an order cannot be cancelled.

    This exception is raised when attempting to cancel an order that is in a
    state where cancellation is not allowed (e.g., already shipped, delivered,
    or cancelled).

    Attributes:
        order_id (int): The ID of the order that cannot be cancelled
        reason (str): The reason why cancellation is not allowed
    """

    def __init__(self, order_id: int, reason: str):
        """
        Initialize OrderCancellationError with order details.

        Args:
            order_id: The ID of the order that cannot be cancelled
            reason: The reason why cancellation is not allowed
        """
        self.order_id = order_id
        self.reason = reason
        super().__init__(f"Cannot cancel order {order_id}: {reason}")


class OrderNotCancelableError(OrderCancellationError):
    """
    Raised when the order's status no longer allows a cancel.

    The order shipped, was delivered or is already canceled: asking again
    gives the same answer. Every other ``OrderCancellationError`` is a
    cancel that failed on the way (a lock that timed out, a write that
    did not go through) and may succeed when it is tried again, so a
    caller that drops refusals must catch this class, not its parent.
    """


class OrderMovedError(OrderNotCancelableError):
    """
    Raised when a cancel was agreed to for an order in one state, and its
    status or payment changed before the cancel took the order's lock.
    """


class ParcelWithCourierError(OrderCancellationError):
    """
    Raised when a customer cancel is refused because the courier would not
    take the parcel back.

    A customer cancel asks the courier to cancel the voucher before the
    order is touched. A courier that refuses (the voucher is already on a
    pickup list, the parcel is already at a locker) leaves the order
    exactly as it was: no status change, no refund, no shipment change.
    """


class CourierUnreachableError(OrderCancellationError):
    """
    Raised when a customer cancel stops because the courier gave no answer.

    The courier could not be reached, failed on its side or rejected the
    call at its auth layer (``CarrierUnavailableError``), so nothing is
    known about the parcel. Like a refusal it leaves the order exactly as
    it was, but asking again later may succeed.
    """


class PaymentError(OrderServiceError):
    """
    Base exception for payment-related errors.

    Raised when operations involving payment processing fail. This includes
    opening a payment, reading its status, webhook processing, and other
    payment-related issues.
    """


class OrderNotPayableError(PaymentError):
    """
    Raised when a payment is asked for an order that cannot be charged:
    paid, no longer open, or past its payment window.

    Attributes:
        refusal (PaymentRefusal): Which of the three
    """

    def __init__(self, refusal: PaymentRefusal):
        self.refusal = refusal
        super().__init__(f"The order is not payable: {refusal}")


class PaymentWindowExpiredError(PaymentError):
    """
    Raised when no hosted payment link the provider can open fits in what
    is left of the order's payment window. A link is never stretched past
    the window.
    """


class PaymentMethodNotOnlineError(PaymentError):
    """
    Raised when a hosted checkout is asked for an order whose pay way has
    no provider that opens one.
    """


class CheckoutSessionFailedError(PaymentError):
    """
    Raised when the provider refused to open a hosted checkout session.

    Attributes:
        provider_error (dict): What the provider answered, passed to the
            client as ``error``
    """

    def __init__(self, provider_error: dict):
        self.provider_error = provider_error
        super().__init__("The provider could not open a checkout session")


class OrderChangedDuringPaymentError(PaymentError):
    """
    Raised when the order was paid, canceled or given another payment
    while the provider opened a session. The session just opened is ended
    and never handed out, so the customer cannot be charged for it.
    """


class DisputeOpenError(PaymentError):
    """
    Raised when a refund is asked for while a cardholder dispute is open on
    the payment: the provider refuses it until the dispute is decided, so
    the refund waits.
    """


class CurrencyMismatchError(PaymentError):
    """
    Raised when a ledger row would be written in another currency than the
    order's: the ledger holds one currency per order, and every sum over it
    adds the amounts without converting. The payment stays at the provider,
    which staff refund from its dashboard.

    Attributes:
        paid (str): The currency of the money that moved
        expected (str): The order's currency
    """

    def __init__(self, *, paid, expected):
        self.paid = str(paid)
        self.expected = str(expected)
        super().__init__(
            _(
                "This payment was made in %(paid)s but the order is in "
                "%(expected)s, so it is not on the order's ledger. Refund it "
                "from the payment provider's dashboard."
            )
            % {"paid": self.paid, "expected": self.expected}
        )


class RefundOutstandingError(OrderServiceError):
    """
    Raised when an order is marked REFUNDED while money paid for it is still
    refundable: the status says the customer was paid back, the ledger says
    not, and the loyalty reversal and the status email would follow the
    status.

    Attributes:
        refundable (Decimal): What the ledger still holds for the order; 0
            for a paid order whose capture the ledger never recorded
    """

    def __init__(self, refundable):
        self.refundable = refundable
        super().__init__(
            f"{refundable} paid for this order has not been refunded yet"
            if refundable > 0
            else "The payment for this order has not been refunded yet"
        )


class PaymentInProgressError(PaymentError):
    """Raised when a hosted payment session of an order has been paid
    and the order does not know it yet: the provider's webhook has not
    landed. No new payment link may be opened: the buyer would pay
    twice. The client asks again a little later
    (``create_checkout_session``'s 409 ``payment_in_progress``).
    """


class PaymentUnreadableError(PaymentInProgressError):
    """Raised where a payment must be ended and its provider did not answer
    in time: a payment may have been made, so nobody acts as if none was
    (``order.checkout.supersede.end_payments``)."""


class PayWayNotChangedError(PaymentError):
    """Raised when the pay way of an order stays as it is
    (``order.lifecycle.pay_way_change``). Its text is for staff: why, and what
    to do about it."""


class OrderHasNoPaymentError(PaymentError):
    """
    Raised when an order's payment is asked about and the order has none
    to ask the provider about: no payment ID, or no pay way.
    """


class PaymentStatusUnavailableError(PaymentError):
    """
    Raised when a payment provider could not be asked where a payment
    stands: a network error, a timeout, a rate limit, an outage, or an
    answer that could not be read.

    It says nothing about the payment. A caller keeps what it holds and
    asks again later; it never records the payment as failed, because the
    sweep cancels an order whose payment failed and the shopper may still
    be paying.

    Attributes:
        payment_id (str): The payment the provider was asked about
    """

    def __init__(self, payment_id: str):
        self.payment_id = payment_id
        super().__init__(
            f"The provider could not be asked about payment {payment_id}"
        )


class ProviderTransactionUnknownError(PaymentStatusUnavailableError):
    """
    Raised when the provider answers that the transaction does not exist
    (Viva's Retrieve Transaction: 404, "Transaction Id does not exist").

    Unavailable to a caller that knows no more: under another store's
    credentials a real transaction reads the same, so a webhook that names
    it is retried and tried against the next store. A caller that already
    verified the rest skips it (a reversal's ``ParentId``).
    """


class WebhookVerificationError(PaymentError):
    """
    Raised when webhook signature verification fails.

    This exception is raised when receiving a webhook from a payment provider
    and the signature verification fails, indicating a potential security issue
    or invalid webhook.

    Attributes:
        provider (str): The payment provider (e.g., 'stripe', 'paypal')
        reason (str): The reason for verification failure
    """

    def __init__(self, provider: str, reason: str):
        """
        Initialize WebhookVerificationError with verification details.

        Args:
            provider: The payment provider (e.g., 'stripe', 'paypal')
            reason: The reason for verification failure
        """
        self.provider = provider
        self.reason = reason
        super().__init__(
            f"Webhook verification failed for {provider}: {reason}"
        )
