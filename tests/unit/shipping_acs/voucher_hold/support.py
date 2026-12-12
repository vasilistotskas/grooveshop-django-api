"""The ACS double and the helpers the voucher hold tests share."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import MagicMock

import requests
from django.utils import timezone

from order.enum.status import OrderStatus
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsVoucherHold
from shipping_acs.tasks.vouchers import create_acs_voucher_for_order
from tests.utils.orders import courier_cash_order

CREATE = "ACS_Create_Voucher"


PROBE = "ACS_Get_Pickup_Lists"


DELETE = "ACS_Delete_Voucher"


#: A voucher request other than the ones a test sends through the task.
OTHER = "0:2026-11-11T10:00:00+00:00"


ALERT = "shipping.alerts.alert_admins_shipment_creation_failed"


def response(status_code: int, body=None, *, text: str | None = None):
    response = MagicMock(spec=requests.Response)
    response.status_code = status_code
    if body is None:
        response.text = text or ""
        response.json.side_effect = ValueError("not JSON")
    else:
        response.text = json.dumps(body)
        response.json.return_value = body
    return response


def answer(value_row: dict | None = None, table: list | None = None):
    return response(
        200,
        {
            "ACSExecution_HasError": False,
            "ACSExecutionErrorMessage": "",
            "ACSOutputResponce": {
                "ACSValueOutput": [value_row or {"Error_Message": None}],
                "ACSTableOutput": {"Table_Data": table or []},
            },
        },
    )


class Acs:
    """ACS behind the HTTP session: answers by alias, records every POST."""

    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.create: list = []
        self.probe = answer()
        self.vouchers = iter(range(7401573000, 7401574000))

    def post(self, url, *, json, headers, timeout):
        self.posts.append(json)
        alias = json["ACSAlias"]
        if alias == PROBE:
            return self._give(self.probe)
        if alias == DELETE:
            return answer()
        assert alias == CREATE, alias
        if self.create:
            return self._give(self.create.pop(0))
        return answer({"Voucher_No": str(next(self.vouchers))})

    @staticmethod
    def _give(outcome):
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome) and not isinstance(outcome, MagicMock):
            return outcome()
        return outcome

    def aliases(self) -> list[str]:
        return [post["ACSAlias"] for post in self.posts]

    def orders_requested(self) -> list[str]:
        return [
            post["ACSInputParameters"]["Reference_Key1"]
            for post in self.posts
            if post["ACSAlias"] == CREATE
        ]


def new_shipment(**kwargs):
    kwargs.setdefault("order", courier_cash_order(status=OrderStatus.PENDING))
    return AcsShipmentFactory(
        voucher_no=None,
        shipment_state=AcsShipmentState.PENDING_CREATION,
        **kwargs,
    )


def read_timeout() -> requests.ReadTimeout:
    return requests.ReadTimeout("Read timed out. (read timeout=15)")


def lose_one_answer(acs, outcome=None):
    """One voucher request reaches ACS and its answer is lost."""
    acs.create.append(outcome or response(502, text="Bad Gateway"))
    shipment = new_shipment()
    result = create_acs_voucher_for_order.run(shipment.order_id)
    assert result["status"] == "voucher_request_unknown"
    return shipment


def open_hold() -> AcsVoucherHold:
    return AcsVoucherHold.objects.get(ended_at__isnull=True)


def wait_is_over(hold: AcsVoucherHold | None = None) -> None:
    hold = hold or open_hold()
    AcsVoucherHold.objects.filter(pk=hold.pk).update(
        last_failure_at=timezone.now()
        - timedelta(seconds=3600 * 2 ** (hold.failed_trials + 1))
    )
