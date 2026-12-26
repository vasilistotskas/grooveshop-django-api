from enum import Enum


class VoucherState(Enum):
    """What a carrier knows of the voucher or parcel of a shipment
    (``ShippingCarrierInterface.voucher``)."""

    #: The carrier issued it.
    ISSUED = "issued"
    #: The carrier was asked for it and the answer is still to come: it is
    #: recorded, or handed to staff, by itself.
    REQUESTED = "requested"
    #: The carrier may hold one that nothing here records, and nothing more is
    #: asked of it by itself: staff settle it from the shipment.
    UNKNOWN = "unknown"
    #: It was canceled, and nothing took its place.
    CANCELED = "canceled"
