from enum import Enum


class ParcelOutcome(Enum):
    """How a carrier says a parcel ended, where the goods are being what
    matters (``ShippingCarrierInterface.parcel_outcome``)."""

    #: Handed to the recipient.
    DELIVERED = "delivered"
    #: Not delivered, and handed back to the store.
    RETURNED = "returned"
    #: Not delivered, and not with the store either: lost, missing, or
    #: expired at its pickup point and still to be brought back.
    NOT_BACK = "not_back"
