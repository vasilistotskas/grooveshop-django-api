"""The ACS double and the helpers the unknown voucher request tests share."""

from __future__ import annotations

import unicodedata

import pytest
from django.db import transaction
from django.utils import timezone

from order.enum.status import OrderStatus
from order.models.history import OrderHistory
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsOutcomeUnknownError,
    AcsRetryableError,
    AcsVoucherRequestUnknownError,
)
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment, AcsVoucherHold
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.tasks.vouchers import create_acs_voucher_for_order
from tests.utils.orders import courier_cash_order

DELETE_NOTE = "Not ours: made in the ACS portal for a return."


V1 = "7401573174"


V2 = "7401573175"


def lost_answer() -> AcsOutcomeUnknownError:
    return AcsOutcomeUnknownError(
        alias="ACS_Create_Voucher",
        error_message="ACS timeout after 15s: Read timed out.",
    )


class Acs:
    """ACS as the traced sequence saw it: the first create is executed
    (V1) but its answer is lost; any later create would mint V2."""

    billing_code = "TEST_BILLING"
    creates: list[dict] = []
    first_error: Exception | None = None
    summaries: dict[str, dict] = {}
    deleted: list[str] = []
    delete_error: Exception | None = None

    def create_voucher(self, params, *, request_id):
        Acs.creates.append(params)
        if len(Acs.creates) == 1 and Acs.first_error is not None:
            raise Acs.first_error
        return {"Voucher_No": V2, "Error_Message": ""}

    def get_multipart_vouchers(self, voucher_no):
        return []

    def tracking_summary(self, voucher_no):
        return Acs.summaries.get(voucher_no, {})

    def delete_voucher(self, voucher_no):
        if Acs.delete_error is not None:
            raise Acs.delete_error
        Acs.deleted.append(voucher_no)


def email_types(sent) -> list[str]:
    return [call.args[0] for call in sent.call_args_list]


def new_shipment(**kwargs):

    return AcsShipmentFactory(
        # A status that needs a voucher: the factory picks one at random,
        # a canceled order included. No tracking number yet: the factory
        # gives half its orders one, and the voucher this order gets is its
        # first (``order_shipment_dispatched``).
        order=courier_cash_order(
            status=OrderStatus.PENDING, tracking_number=""
        ),
        voucher_no=None,
        shipment_state=AcsShipmentState.PENDING_CREATION,
        **kwargs,
    )


def run_task_with_retries(order_id: int) -> dict | None:
    """The task as Celery runs it: re-run on every retryable error, up to
    ``max_retries`` times."""
    result = None
    for _attempt in range(create_acs_voucher_for_order.max_retries + 1):
        try:
            result = create_acs_voucher_for_order.run(order_id)
        except AcsRetryableError:
            continue
        break
    return result


def notes(order_id: int) -> list[str]:
    """The order's notes about ACS vouchers (checkout writes others)."""
    return [
        h.new_value["note"]
        for h in OrderHistory.objects.filter(
            order_id=order_id, change_type="NOTE"
        )
        if "voucher" in h.new_value["note"]
    ]


def as_acs_prints_it(order) -> str:
    """The recipient as ACS's tracking summary spells it: upper case,
    without accents (manual p. 19 shows only masked upper-case values)."""

    name = f"{order.first_name} {order.last_name}".upper()
    return "".join(
        c
        for c in unicodedata.normalize("NFD", name)
        if not unicodedata.combining(c)
    )


def worker_b_finds_the_claim_expired(shipment) -> None:
    """Another worker records the outcome of the request holding the
    claim as unknown, through the code that does it."""

    with transaction.atomic():
        locked = AcsShipment.objects.select_for_update().get(pk=shipment.pk)
        AcsMintClaims._set_voucher_request_unknown(locked)


def unknown_shipment(acs):
    shipment = new_shipment()
    with pytest.raises(AcsVoucherRequestUnknownError):
        AcsVoucherMinting.create_voucher_for_order(shipment.order)
    shipment.refresh_from_db()
    return shipment


def another_request_was_in_flight() -> None:
    """Let the next request be sent although an answer was just lost.

    A lost answer holds the store's further voucher requests (#631), so
    two orders are both of unknown outcome only when both requests were
    in flight when ACS failed. These tests are about what staff do with
    two such orders, not about the hold.
    """
    AcsVoucherHold.objects.filter(ended_at__isnull=True).update(
        ended_at=timezone.now()
    )
