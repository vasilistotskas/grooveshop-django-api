"""The order's ``purchase`` to GA4, at the moment the shopper's own tag
reports it.

* ``order.signals.order_paid``: an order paid online, when the provider's
  webhook confirms it (seconds after checkout), or by staff.
* ``order.signals.order_created``: an order paid offline (cash on
  delivery). The success page reports it when it is placed, and the
  courier's remittance, which sends ``order_paid``, can come days later:
  sent then, the server's copy would carry a far later time than the tag's,
  and Google documents no window for deduplicating the two. The log has one
  row per order, so the later ``order_paid`` sends nothing.

Whether anything is sent is decided in the task (``ga4_mp.tasks``).
"""

from __future__ import annotations

from typing import Any

from django.dispatch import receiver

from ga4_mp.tasks import schedule_purchase
from order.signals import order_created, order_paid
from pay_way.enum.settlement import PaySettlement


@receiver(order_paid, dispatch_uid="ga4_mp.send_purchase")
def _on_order_paid(sender: Any, order: Any, **kwargs: Any) -> None:
    schedule_purchase(order.id)


@receiver(order_created, dispatch_uid="ga4_mp.send_offline_purchase")
def _on_order_created(sender: Any, order: Any, **kwargs: Any) -> None:
    pay_way = getattr(order, "pay_way", None)
    if (
        pay_way is not None
        and PaySettlement(pay_way.settlement) != PaySettlement.ONLINE
    ):
        schedule_purchase(order.id)
