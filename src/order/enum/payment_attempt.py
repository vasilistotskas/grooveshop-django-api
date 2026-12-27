"""What the order's history says of a payment attempt that paid nothing."""

from enum import StrEnum

#: The key of ``OrderHistory.new_value`` that marks a note about a payment
#: attempt; its value is a :class:`PaymentAttempt`.
NOTE_OF_ATTEMPT = "payment_attempt"


class PaymentAttempt(StrEnum):
    REFUSED = "refused"
    #: The shopper was asked for one more step, such as 3D Secure.
    PROMPTED = "prompted"
