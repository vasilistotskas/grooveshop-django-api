"""The order's purchase to Google Ads, at the moment the shopper's own tag
reports the conversion.

* ``order.signals.order_paid``: an order paid online, when the provider's
  webhook confirms it (seconds after checkout), or by staff.
* ``order.signals.order_created``: an order paid offline (cash on
  delivery), which the success page reports when it is placed; the
  courier's remittance, which sends ``order_paid``, can come days later.
  The log has one row per order, so the later ``order_paid`` sends nothing
  (the same rule as ``ga4_mp.signals`` and ``meta_capi.signals``).

Whether anything is sent is decided in the task (``google_ads_dm.tasks``).
"""

from __future__ import annotations

from typing import Any

from django.dispatch import receiver

from google_ads_dm.tasks import schedule_purchase
from order.signals import order_created, order_paid
from pay_way.enum.settlement import PaySettlement


@receiver(order_paid, dispatch_uid="google_ads_dm.send_purchase")
def _on_order_paid(sender: Any, order: Any, **kwargs: Any) -> None:
    schedule_purchase(order.id)


@receiver(order_created, dispatch_uid="google_ads_dm.send_offline_purchase")
def _on_order_created(sender: Any, order: Any, **kwargs: Any) -> None:
    pay_way = getattr(order, "pay_way", None)
    if (
        pay_way is not None
        and PaySettlement(pay_way.settlement) != PaySettlement.ONLINE
    ):
        schedule_purchase(order.id)
