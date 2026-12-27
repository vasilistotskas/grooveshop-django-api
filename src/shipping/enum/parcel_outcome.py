from enum import Enum


class ParcelOutcome(Enum):
    """How a carrier says a parcel ended, or why it has not arrived
    (``ShippingCarrierInterface.parcel_outcome``).

    What each does to the order is ``shipping.parcel_reports``."""

    #: Handed to the recipient.
    DELIVERED = "delivered"
    #: Not delivered, and handed back to the store.
    RETURNED = "returned"
    #: Not delivered, and on its way back to the store.
    COMING_BACK = "coming_back"
    #: Past its time at the pickup point. The customer may still collect it;
    #: if not, it comes back.
    UNCOLLECTED = "uncollected"
    #: The carrier cannot find it and looks for it. It may still be delivered.
    LOOKED_FOR = "looked_for"
    #: Canceled before the carrier took it: it never left the store.
    NEVER_LEFT = "never_left"
    #: Its voucher was canceled, before the pickup or while it traveled: the
    #: carrier's record does not say where the goods are.
    UNCLEAR = "unclear"


MAY_STILL_ARRIVE: frozenset[ParcelOutcome] = frozenset(
    {ParcelOutcome.UNCOLLECTED, ParcelOutcome.LOOKED_FOR}
)
"""The parcel has not arrived when it should, and still may: a person has to
look at its order."""

NOT_WITH_THE_STORE: frozenset[ParcelOutcome] = MAY_STILL_ARRIVE | {
    ParcelOutcome.COMING_BACK
}
"""Neither the recipient nor the store has the goods."""
