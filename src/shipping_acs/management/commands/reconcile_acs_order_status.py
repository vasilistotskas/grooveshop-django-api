"""Replay the order-status transition for shipments the poll can't revisit.

The poll applies a shipment's state to its order when the state changes, so a
terminal one (DELIVERED, RETURNED, CANCELED, LOST) is applied exactly once.
``poll_acs_tracking_batch`` (``src/shipping_acs/tasks/tracking.py``) leaves
terminal shipments alone afterwards, except a returned one it follows until
the store has the parcel, and that one changes state no more either. If the
single attempt failed, the order is stranded forever, and
``check_stale_acs_shipments`` excludes terminal states too, so nothing even
complains.

That is not hypothetical. On 2026-09-08 production held nine orders in
PROCESSING whose ACS parcel had come back months earlier — 67, 68, 97, 98,
107, 120, 126, 135 and 156, the oldest returned 2026-05-29. All nine
predate the step through SHIPPED
(``shipping.parcel_reports.move_order``): the state machine forbids
PROCESSING -> RETURNED, every poll's attempt was rejected, and by the time
bridging existed the shipments were terminal and out of scope.

Deliberately a command, not a task. This repairs history, and history
should be repaired when someone is watching: it defaults to a dry run and
writes only under ``--apply``.

Customer notifications are suppressed. These transitions are months late;
"your order was returned" about a July parcel would confuse, not inform.
Internal state still flows — history rows, signals, the state machine.

A RETURNED transition does not touch stock: whether the returned goods
went back on the shelf is a separate, physical question (confirmed with
the site owner on 2026-09-08 that stock was already correct for the nine
above). A CANCELED shipment — a voucher retired before the parcel ever
left — is different: the shared transition routes that order through
``OrderCancellation.cancel_order``, so stock IS restored, the payment settled
and the cancellation recorded exactly as a staff cancel would.

An order that follows another parcel by now is listed and left alone.
"""

from django.core.management.base import BaseCommand
from django.db import connection, transaction

from core.management.tenant_mixin import TenantCommandMixin
from shipping.followed_parcel import order_follows
from shipping.locks import lock_with_order
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment
from shipping_acs.services.order_status import AcsOrderStatus


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Re-apply the order-status transition for ACS shipments already in "
        "a terminal state whose order disagrees (dry run unless --apply)."
    )

    # Orders and shipments are tenant-schema tables; the public schema
    # holds pre-multi-tenant legacy rows at best.
    require_tenant_scope = True

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help=(
                "Persist the transitions. Without it the command only "
                "reports what it would change."
            ),
        )
        parser.add_argument(
            "--order",
            type=int,
            action="append",
            dest="orders",
            help=(
                "Limit to this order id (repeatable). Omit to consider "
                "every terminal shipment in the schema."
            ),
        )
        self.add_tenant_arguments(parser)

    def handle(self, *args, **options):
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                self._handle_for_schema(*args, **options)

    def _handle_for_schema(self, *args, **options):
        # The states poll_acs_tracking excludes, minus PENDING_CREATION
        # (no voucher was ever minted, so there is nothing to replay).
        terminal_states = [
            AcsShipmentState.DELIVERED,
            AcsShipmentState.RETURNED,
            AcsShipmentState.CANCELED,
            AcsShipmentState.LOST,
        ]

        apply_changes: bool = options["apply"]
        only_orders: list[int] | None = options.get("orders")
        schema = connection.schema_name

        queryset = AcsShipment.objects.filter(
            shipment_state__in=terminal_states,
            order__isnull=False,
        ).select_related("order")
        if only_orders:
            queryset = queryset.filter(order_id__in=only_orders)

        drifted = []
        retired_on_shipped = []
        replaced = []
        for shipment in queryset.order_by("order_id"):
            order = shipment.order
            before = order.status
            if not order_follows(shipment):
                replaced.append((shipment, order))
                continue
            # The SAME function the live poll uses to decide, asked
            # without writing. A None means order and shipment already
            # agree, or the order is somewhere the mapping won't move it.
            expected = AcsOrderStatus.order_status_for_shipment_state(
                shipment.shipment_state, before
            )
            if expected is None:
                if AcsOrderStatus.voucher_retired_on_shipped_order(
                    shipment.shipment_state, before
                ):
                    retired_on_shipped.append((shipment, order))
                continue
            drifted.append((shipment, order, before, expected))

        # Not drift: a shipped order is never canceled for a voucher
        # retired after the fact. Listed (in the dry run and under
        # ``--apply``) because someone should look at it.
        if retired_on_shipped:
            self.stdout.write(
                self.style.NOTICE(
                    f"{schema}: {len(retired_on_shipped)} voucher(s) retired "
                    "on an order that already shipped (left alone):"
                )
            )
        for shipment, order in retired_on_shipped:
            self.stdout.write(
                self.style.NOTICE(
                    f"  order {order.id}: {order.status}, but shipment "
                    f"{shipment.voucher_no or '-'} is "
                    f"{shipment.shipment_state}. Check that the parcel was "
                    "not on its way when the voucher was retired."
                )
            )

        # Not drift either: the order goes by another parcel.
        for shipment, order in replaced:
            self.stdout.write(
                self.style.NOTICE(
                    f"{schema}: order {order.id}: {order.status}, left alone: "
                    f"it follows {order.tracking_number}, not shipment "
                    f"{shipment.voucher_no or '-'} "
                    f"({shipment.shipment_state})."
                )
            )

        if not drifted:
            summary = (
                f"{schema}: no order disagrees with a terminal shipment "
                "state to repair."
                if retired_on_shipped or replaced
                else f"{schema}: every terminal ACS shipment agrees with "
                "its order status."
            )
            self.stdout.write(self.style.SUCCESS(summary))
            return

        self.stdout.write(
            self.style.WARNING(
                f"{schema}: {len(drifted)} order(s) disagree with a terminal "
                "shipment state."
            )
        )
        for shipment, order, before, expected in drifted:
            self.stdout.write(
                f"  order {order.id}: {before} -> {expected}  "
                f"(shipment {shipment.voucher_no or '-'} is "
                f"{shipment.shipment_state}, payment {order.payment_status})"
            )

        if not apply_changes:
            self.stdout.write(
                self.style.WARNING(
                    "Dry run — nothing written. Re-run with --apply to "
                    "persist these transitions."
                )
            )
            return

        applied = 0
        failed = 0
        for shipment, order, before, expected in drifted:
            try:
                with transaction.atomic():
                    AcsOrderStatus._apply_order_status_transition(
                        lock_with_order(
                            AcsShipment.objects.filter(pk=shipment.pk)
                        ),
                        silent_for_customer=True,
                    )
            except Exception as exc:
                failed += 1
                self.stderr.write(
                    self.style.ERROR(
                        f"  order {order.id}: {type(exc).__name__}: {exc}"
                    )
                )
                continue
            after = (
                AcsShipment.objects.filter(pk=shipment.pk)
                .values_list("order__status", flat=True)
                .first()
            )
            if after == before:
                # The state machine refused and logged why; surface it
                # here too rather than reporting a silent success.
                failed += 1
                self.stderr.write(
                    self.style.ERROR(
                        f"  order {order.id}: still {before} — the state "
                        "machine rejected the transition, see the "
                        "shipping_acs.services.order_status warnings"
                    )
                )
                continue
            applied += 1
            self.stdout.write(
                self.style.SUCCESS(f"  order {order.id}: {before} -> {after}")
            )

        summary = f"{schema}: {applied} transitioned, {failed} unresolved"
        self.stdout.write(
            (self.style.WARNING if failed else self.style.SUCCESS)(summary)
        )
