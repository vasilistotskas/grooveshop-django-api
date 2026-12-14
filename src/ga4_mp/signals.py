"""``order.signals.order_paid`` → the order's ``purchase`` to GA4.

The signal every paid order sends, whichever way it was paid: an online
provider's webhook, a courier's cash-on-delivery remittance, staff. Whether
anything is sent is decided in the task (``ga4_mp.tasks``).
"""

from __future__ import annotations

from typing import Any

from django.dispatch import receiver

from ga4_mp.tasks import schedule_purchase
from order.signals import order_paid


@receiver(order_paid, dispatch_uid="ga4_mp.send_purchase")
def _on_order_paid(sender: Any, order: Any, **kwargs: Any) -> None:
    schedule_purchase(order.id)
