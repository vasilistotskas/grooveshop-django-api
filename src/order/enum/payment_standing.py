from enum import StrEnum


class PaymentStanding(StrEnum):
    """Where the payment of an unpaid order stands at its provider
    (``PaymentProvider.read_payment``), for a checkout that would replace
    the order (``order.checkout.supersede``)."""

    #: Nobody can pay it: its links expired or were canceled.
    ENDED = "ended"
    #: A link can still be paid, and nobody is paying it.
    PAYABLE = "payable"
    #: It was paid, or is being paid: the answer is due within minutes.
    IN_PROGRESS = "in_progress"
    #: The buyer submitted a payment that takes days to land or fail.
    SUBMITTED = "submitted"
