"""The payments of an order that ended when staff changed how it is paid.

The change ends them at their provider (``order.lifecycle.pay_way_change``),
and the provider's events about them can come later. The order keeps every
reference, so that one which was paid all the same still finds it and settles
it; and it keeps which of them are over, because the new pay way can be of the
same provider. A late failure, or a late word of a payment submitted, about one
of these says nothing of the payment the order waits for now.
"""

from __future__ import annotations

from order.models.order import RETIRED_PAYMENTS_KEY, Order
from order.payments import payment as payment_module


def retired_payments(order: Order) -> list[str]:
    """The references that are over once the pay way of *order* changes: those
    an earlier change retired, and every one it records now, whichever
    provider issued it (its pay way may be gone)."""
    references = list((order.metadata or {}).get(RETIRED_PAYMENTS_KEY) or [])
    for provider_class in payment_module.registered_provider_classes():
        references.extend(provider_class.issued_references(order))
    return list(dict.fromkeys(references))


def is_retired(order: Order, reference: object) -> bool:
    """Whether the payment *reference* (a Stripe session or intent, a Viva
    order code) is one from before *order* was given another pay way."""
    retired = (order.metadata or {}).get(RETIRED_PAYMENTS_KEY) or []
    return str(reference) in retired
