"""An order's parcel and what its courier says of it, for the tests of what a
report, or the cash it brought, does to the order."""

from __future__ import annotations

import uuid
from datetime import timedelta
from itertools import count
from unittest.mock import MagicMock, patch

from django.core import mail
from django.utils import timezone, translation
from django.utils.translation import gettext
from djmoney.money import Money

from core.utils.i18n import store_language
from notification.models.notification import Notification
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from shipping.models import ShippingProvider
from shipping.parcel_reports import NOTE_KEY
from shipping_acs.models import AcsShipment
from shipping_acs.services.cod import AcsCod
from shipping_acs.services.tracking import AcsTracking
from shipping_acs.tasks.tracking import poll_acs_tracking_batch
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.tracking import BoxNowTracking
from shipping_boxnow.tasks import poll_boxnow_tracking_batch

PROCESSING, SHIPPED, DELIVERED, COMPLETED, RETURNED = (
    OrderStatus.PROCESSING,
    OrderStatus.SHIPPED,
    OrderStatus.DELIVERED,
    OrderStatus.COMPLETED,
    OrderStatus.RETURNED,
)
PENDING, PAID, UNPAID = (
    PaymentStatus.PENDING,
    PaymentStatus.COMPLETED,
    PaymentStatus.CANCELED,
)
CARRIERS = ["acs", "boxnow"]
AMOUNT = Money(20, "EUR")
B = ("EL-B", "ELTA")


class Parcel:
    """The parcel of an order's shipment, and what its courier says of it."""

    def __init__(self, code: str, order: Order, monkeypatch) -> None:
        self.code, self.order, self.monkeypatch = code, order, monkeypatch
        self.clock = count(1)
        self.number = {
            "acs": lambda: self.row.voucher_no,
            "boxnow": lambda: self.row.parcel_id,
        }[code]()

    @property
    def row(self):
        model = {"acs": AcsShipment, "boxnow": BoxNowShipment}[self.code]
        return model.objects.get(order=self.order)

    def reports(self, what: str) -> None:
        {"acs": self._polled, "boxnow": self._webhook}[self.code](what)

    def is_asked_about(self) -> bool:
        """Whether its courier's batch asks about it now."""
        asked: list[int] = []
        app = f"shipping_{self.code}"
        type(self.row).objects.update(
            last_polled_at=None,
            **({"next_poll_at": None} if self.code == "acs" else {}),
        )
        tasks, batch, one, unconfigured = {
            "acs": (
                f"{app}.tasks.tracking",
                poll_acs_tracking_batch,
                "poll_acs_tracking_one",
                "common.skip_if_acs_unconfigured",
            ),
            "boxnow": (
                f"{app}.tasks",
                poll_boxnow_tracking_batch,
                "poll_boxnow_tracking_one",
                "_skip_if_boxnow_unconfigured",
            ),
        }[self.code]
        with (
            patch(f"{tasks}.{unconfigured}", return_value=False),
            patch(
                f"{tasks}.{one}.apply_async",
                side_effect=lambda args, **_options: asked.extend(args),
            ),
        ):
            batch()
        return self.row.pk in asked

    def _polled(self, what: str) -> None:
        client = MagicMock()
        client.return_value.tracking_summary.return_value = {
            "on_its_way": {"shipment_status": 2},
            "arriving": {"shipment_status": 4},
            "delivered": {"shipment_status": 5, "delivery_flag": 1},
            "coming_back": {"returned_flag": 1, "delivery_flag": 0},
            "back": {"returned_flag": 1, "delivery_flag": 1},
        }[what]
        client.return_value.tracking_details.return_value = []
        self.monkeypatch.setattr("shipping_acs.client.AcsClient", client)
        AcsTracking.poll_shipment_tracking(self.row)

    def _webhook(self, what: str) -> None:
        event = {
            "on_its_way": "accepted-to-locker",
            "arriving": "final-destination",
            "coming_back": "accepted-for-return",
            "back": "returned",
        }.get(what, what)
        moment = timezone.now() + timedelta(seconds=next(self.clock))
        BoxNowTracking.apply_webhook_event(
            {
                "id": str(uuid.uuid4()),
                "data": {
                    "parcelId": self.number,
                    "parcelState": event,
                    "event": event,
                    "time": moment.isoformat(),
                },
            }
        )

    def pays_out(self) -> None:
        """The courier's proof of the cash: ACS's payout statement, the
        delivery itself at a BOX NOW locker."""
        if self.code == "boxnow":
            self.reports("delivered")
            return
        client = MagicMock()
        client.return_value.cod_beneficiary_info.return_value = [
            {
                "POD": self.number,
                "Parcel_COD_Amount": str(AMOUNT.amount),
                "COD_Payment_Date": "2026-12-27T00:00:00",
            }
        ]
        self.monkeypatch.setattr("shipping_acs.client.AcsClient", client)
        AcsCod.reconcile_cod_payouts(silent_for_customer=True)


def standing_of(parcel: Parcel) -> tuple[str, str]:
    return Order.objects.values_list("status", "payment_status").get(
        pk=parcel.order.pk
    )


def notes_of(parcel: Parcel) -> list[str]:
    return list(
        OrderHistory.objects.filter(
            order=parcel.order, new_value__has_key=NOTE_KEY
        )
        .order_by("pk")
        .values_list("new_value__note", flat=True)
    )


def note_texts(parcel: Parcel, *notes, **details) -> list[str]:
    with translation.override(store_language()):
        return [
            gettext(str(note)).format(
                carrier=ShippingProvider.objects.get(code=parcel.code).name,
                number=parcel.number,
                followed=B[0],
                amount=AMOUNT,
                **details,
            )
            for note in notes
        ]


def cash_collections(parcel: Parcel) -> list[tuple[str, Money]]:
    rows = PaymentTransaction.objects.filter(
        order=parcel.order, kind=PaymentTransactionKind.COD_COLLECTION
    ).order_by("pk")
    return [(row.provider_reference, row.amount) for row in rows]


def customer_heard_nothing() -> bool:
    return not mail.outbox and not Notification.objects.exists()


def to_refund() -> list[Order]:
    return list(Order.objects.refund_owed())
