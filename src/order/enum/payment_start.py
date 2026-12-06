from enum import StrEnum


class PaymentRefusal(StrEnum):
    """Why a payment cannot be started for an order
    (``order.payments.start.PaymentStartService.refusal``).

    Checked in this order: an order paid past its window is "already
    paid", not "expired".
    """

    #: The order owes nothing: its payment is settled.
    ALREADY_PAID = "already_paid"
    #: The order is not waiting for its payment: it was canceled, or
    #: moved on from PENDING.
    NOT_OPEN = "not_open"
    #: The total payment window ran out (``payment_hold.window_closed``).
    WINDOW_EXPIRED = "window_expired"
