"""The BoxNow double and the helpers the orphan-parcel tests share."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import urlsplit

from django.conf import settings as django_settings
from django.core import cache as django_cache
from django.utils import timezone

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models.history import OrderHistory
from pay_way.factories import PayWayFactory
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.enum.payment_mode import BoxNowPaymentMode
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.models import BoxNowShipment
from tests.unit.shipping_boxnow.test_client_error_mapping import (
    _response,
    _token,
)

_CREATE = ("POST", "/api/v1/delivery-requests")


_LOOKUP = ("GET", "/api/v1/parcels")


_P410 = {
    "code": "P410",
    "message": (
        "Order number conflict. You are trying to create a delivery "
        "request for order ID that has already been created."
    ),
}


def _cancel(parcel_id: str) -> tuple[str, str]:
    return ("POST", f"/api/v1/parcels/{parcel_id}:cancel")


#: The locker every shipment here is created for, and every listed
#: parcel's ``destination.locationId`` unless a test says otherwise.
_LOCKER = "apm-0606"


#: One ``GET /api/v1/parcels`` per payment mode: the parameter defaults to
#: ``prepaid`` (API Manual v7.2, §6.5.3; partner-api-1.68.yaml).
_LOOKUPS = [_LOOKUP] * len(BoxNowPaymentMode.values)


def _parcel(
    parcel_id: str,
    state: str,
    *,
    delivery_request: dict | None = None,
    **extra: Any,
) -> dict:
    """One row of ``GET /api/v1/parcels`` (partner-api-1.68.yaml)."""
    return {
        "id": parcel_id,
        "state": state,
        "cancelationRequested": False,
        "deliveryRequest": {
            "orderNumber": "ignored",
            "paymentMode": BoxNowPaymentMode.PREPAID,
            "amountToBeCollected": "0.00",
            "destination": {"locationId": _LOCKER},
            **(delivery_request or {}),
        },
        **extra,
    }


def _page(*parcels: dict, next_token: str | None = None) -> Any:
    pagination = {"first": "a", "last": "a"}
    if next_token is not None:
        pagination["next"] = next_token
    return _response(
        200,
        {
            "pagination": pagination,
            "count": len(parcels),
            "data": list(parcels),
        },
    )


class _Listing:
    """What BoxNow lists under an ``orderNumber``, asked once per mode.

    Each request is answered with the rows of the payment mode it asks
    for, ``prepaid`` when it names none (the parameter's documented
    default), until every mode was asked.
    """

    def __init__(self, parcels: tuple[dict, ...]) -> None:
        self.parcels = parcels
        self.unasked = set(BoxNowPaymentMode.values)

    def answer(self, params: dict | None) -> Any:
        mode = (params or {}).get("paymentMode", BoxNowPaymentMode.PREPAID)
        self.unasked.discard(mode)
        return _page(
            *(
                row
                for row in self.parcels
                if row["deliveryRequest"]["paymentMode"] == mode
            )
        )


def _lookup(*parcels: dict) -> _Listing:
    return _Listing(parcels)


class FakeBoxNowHttp:
    """The ``requests`` session under ``BoxNowClient``.

    Each ``(method, path)`` answers from its own queue, in order; an entry
    that is an exception is raised instead, and a callable is called and
    its result answered (something that happens while BoxNow answers). A
    ``_Listing`` stays first in the queue until each mode was asked.
    Every request is recorded.
    """

    def __init__(self, **_: Any) -> None:
        self.answers: dict[tuple[str, str], list[Any]] = {}
        self.calls: list[tuple[str, str, dict | None]] = []
        self.post = MagicMock(return_value=_token())

    def answer(self, route: tuple[str, str], *answers: Any) -> None:
        self.answers.setdefault(route, []).extend(answers)

    def request(self, *, method: str, url: str, **kwargs: Any) -> Any:
        route = (method, urlsplit(url).path)
        self.calls.append((*route, kwargs.get("params")))
        queue = self.answers.get(route)
        if not queue:
            raise AssertionError(f"unexpected BoxNow request {route}")
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer) and not isinstance(answer, MagicMock):
            answer = answer()
        if isinstance(answer, _Listing):
            page = answer.answer(kwargs.get("params"))
            if answer.unasked:
                queue.insert(0, answer)
            return page
        return answer

    def routes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.calls]


def _paid_order(**kwargs: Any):
    """A paid order waiting for its first parcel, so no tracking number.

    ``OrderFactory`` gives half of its orders a random one, which the
    assertions that nothing was saved would then read as ours.
    """
    kwargs.setdefault("tracking_number", "")
    return OrderFactory(
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.COMPLETED,
        **kwargs,
    )


def _pending_shipment(order=None, **metadata: Any):
    return BoxNowShipmentFactory(
        order=order or _paid_order(),
        parcel_state=BoxNowParcelState.PENDING_CREATION,
        locker_external_id=_LOCKER,
        payment_mode=BoxNowPaymentMode.PREPAID,
        metadata=metadata,
    )


def _after_a_lost_answer(order=None):
    """A shipment whose creation reached BoxNow and lost its answer.

    What ``create_shipment_for_order`` leaves after a read timeout: the
    claim released, the retryable error recorded, no parcel number.
    """
    return _pending_shipment(
        order,
        mint_started_at=None,
        last_error={
            "type": "BoxNowAPIError",
            "code": None,
            "message": "BoxNow timeout after 10s",
            "status_code": 0,
            "response_text": "",
        },
    )


def _canceled_while_boxnow_answers(shipment, answer: Any):
    """BoxNow's answer, delivered after the row was cancelled locally.

    What a cancel made once the claim's TTL ran out looks like to phase 3
    of a slow creation.
    """

    def deliver() -> Any:
        type(shipment).objects.filter(pk=shipment.pk).update(
            parcel_state=BoxNowParcelState.CANCELED,
            cancel_requested_at=timezone.now(),
        )
        return answer

    return deliver


def _settled(order=None, **metadata: Any) -> BoxNowShipment:
    """A creation whose answer was lost, stamped uncertain longer ago than
    ``BOXNOW_CREATION_SETTLE_SECONDS``: what the creation task's retries
    leave once they run out (about 30 s of backoff, far inside the window).
    """
    shipment = _after_a_lost_answer(order)
    stamp = timezone.now() - timedelta(
        seconds=django_settings.BOXNOW_CREATION_SETTLE_SECONDS + 1
    )
    BoxNowShipment.objects.filter(pk=shipment.pk).update(
        metadata={
            **shipment.metadata,
            "creation_uncertain_at": stamp.isoformat(),
            **metadata,
        }
    )
    shipment.refresh_from_db()
    return shipment


def _canceled_order():
    order = _paid_order()
    type(order).objects.filter(pk=order.pk).update(status=OrderStatus.CANCELED)
    order.refresh_from_db()
    return order


def _refunded_in_full_order():
    """A card order whose payment all went back while it is PROCESSING:
    it ships nothing (``Order.ships_nothing``)."""
    order = _paid_order(pay_way=PayWayFactory.create_online_payment())
    type(order).objects.filter(pk=order.pk).update(
        payment_status=PaymentStatus.REFUNDED
    )
    order.refresh_from_db()
    assert order.status == OrderStatus.PROCESSING
    assert order.ships_nothing
    return order


def _notes(order) -> list[str]:
    return [
        row.new_value["note"]
        for row in OrderHistory.objects.filter(order=order, change_type="NOTE")
    ]


def _age_the_stamp(shipment) -> None:
    """Move a stamp the creation wrote past the settle time."""
    metadata = BoxNowShipment.objects.get(pk=shipment.pk).metadata
    assert metadata["creation_uncertain_at"]
    stamp = timezone.now() - timedelta(
        seconds=django_settings.BOXNOW_CREATION_SETTLE_SECONDS + 1
    )
    BoxNowShipment.objects.filter(pk=shipment.pk).update(
        metadata={**metadata, "creation_uncertain_at": stamp.isoformat()}
    )


def _token_answers(http, response) -> None:
    """The token endpoint's next answers; the token cache starts empty."""
    django_cache.cache.clear()
    http.post.return_value = response


def _locked_tables(queries) -> list[str]:
    """The table each ``SELECT ... FOR UPDATE`` names first, in order."""
    tables = []
    for query in queries:
        sql = query["sql"]
        if "FOR UPDATE" in sql:
            match = re.search(r'FROM "(\w+)"', sql)
            tables.append(match.group(1) if match else sql[:40])
    return tables


def _rate_limited(retry_after: str | None = None, status: int = 429) -> Any:
    response = _response(status, {"message": "Too many requests"})
    response.headers = (
        {} if retry_after is None else {"Retry-After": retry_after}
    )
    return response
