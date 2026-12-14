"""The order's ``purchase`` to GA4, at the moment the shopper's own tag
reports it.

* ``order.signals.order_paid``: an order paid online, when the provider's
  webhook confirms it (seconds after checkout), or by staff. Offline orders
  are ignored here so switching reporting on between placement and the
  courier's remittance cannot send the purchase with the remittance time.
* ``order.signals.order_created``: an order paid offline (cash on
  delivery). The success page reports it when it is placed, and the
  courier's remittance, which sends ``order_paid``, can come days later:
  sent then, the server's copy would carry a far later time than the tag's,
  and Google documents no window for deduplicating the two.

Whether anything is sent is decided in the task (``ga4_mp.tasks``).
"""

from __future__ import annotations

from typing import Any

from django.dispatch import receiver

from ga4_mp.tasks import schedule_purchase
from order.signals import order_created, order_paid
from pay_way.enum.settlement import PaySettlement


def _is_offline_settlement(order: Any) -> bool:
    """True when *order* carries a pay way that settles offline."""
    pay_way = getattr(order, "pay_way", None)
    return (
        pay_way is not None
        and PaySettlement(pay_way.settlement) != PaySettlement.ONLINE
    )


@receiver(order_paid, dispatch_uid="ga4_mp.send_purchase")
def _on_order_paid(sender: Any, order: Any, **kwargs: Any) -> None:
    if not _is_offline_settlement(order):
        schedule_purchase(order.id)


@receiver(order_created, dispatch_uid="ga4_mp.send_offline_purchase")
def _on_order_created(sender: Any, order: Any, **kwargs: Any) -> None:
    if _is_offline_settlement(order):
        schedule_purchase(order.id)
