"""Celery tasks for the ACS shipping integration, one module per concern.

Celery's autodiscovery imports ``shipping_acs.tasks`` and nothing under it,
so this package imports its modules for their ``@shared_task`` side effect:
a worker, beat and the task-name lock see every task. A task module added
here is added to this import. Callers import a task from its own module
(``vouchers``, ``tracking``, ``cod``, ``maintenance``), never from the
package. Every task keeps the name it has in the registry
(``shipping_acs.tasks.<fn>``, or its ``tenant.tasks.fanout_*`` name).

Schedule (registered in ``settings.CELERY_BEAT_SCHEDULE``):

* ``sync-acs-stations`` — daily 03:00 Europe/Athens (Phase 2 only).
* ``issue-acs-pickup-list`` — Mon–Fri 16:30 Europe/Athens.
* ``poll-acs-tracking`` — every 15 minutes.
* ``issue-held-acs-vouchers`` — every 5 minutes.
* ``reconcile-acs-cod-payouts`` — daily 02:30 Europe/Athens.
* ``alert-unremitted-acs-cod`` — daily 03:00 Europe/Athens, after the
  reconcile so an overnight payout is already recorded.

Idempotency:
* ``create_acs_voucher_for_order`` — service method returns the
  existing shipment when ``voucher_no`` is already set.
* ``poll_acs_tracking_one`` — ``AcsTrackingEvent.event_fingerprint``
  unique constraint dedupes events.
* ``issue_daily_acs_pickup_list`` — service method returns ``None``
  when no candidate vouchers exist.
"""

from shipping_acs.tasks import (
    cod,
    common,
    fanout,
    maintenance,
    tracking,
    vouchers,
)

__all__ = ("cod", "common", "fanout", "maintenance", "tracking", "vouchers")
