"""The payment services' module boundaries: each moved entry point is
reachable at its new home and gone from ``order.payments.service``, which
keeps only the settlement of a paid event (django#578)."""

from __future__ import annotations

import importlib
import inspect

import pytest

from order.lifecycle.tracking import add_tracking_info
from order.payments.service import PaymentSettlementService


def _payments_module(name: str):
    return importlib.import_module(f"order.payments.{name}")


@pytest.mark.parametrize(
    ("module", "service", "entry_points"),
    [
        (
            "payment_review",
            "PaymentReviewService",
            (
                "is_payment_after_cancel",
                "record_payment_after_cancel",
                "flag_payment_mismatch",
                "report_payment_without_order",
                "alert_payment_without_order",
            ),
        ),
        (
            "payment_poll",
            "PaymentPollService",
            ("get_payment_status", "settle_polled_completion"),
        ),
        (
            "offline_settlement",
            "OfflineSettlementService",
            ("confirm_offline_payment", "settle_cod_payment"),
        ),
    ],
)
def test_payment_split_entry_points_live_in_their_own_service(
    module, service, entry_points
):
    owner = getattr(_payments_module(module), service)

    for name in entry_points:
        assert callable(getattr(owner, name))
        assert not hasattr(PaymentSettlementService, name)


def test_payment_split_review_keeps_its_claim_constants():
    review = _payments_module("payment_review")

    assert review.PAYMENT_WITHOUT_ORDER_CLAIM_KEY.format(payment_id="pi_1")
    assert review.PAYMENT_AFTER_CANCEL_CLAIM_KEY.format(payment_id="pi_1")
    assert review.PAYMENT_MISMATCH_CLAIM_KEY.format(
        order_id=1, payment_id="pi_1"
    )
    assert review.PAYMENT_ALERT_CLAIM_TTL > 0
    settlement = _payments_module("service")
    assert not hasattr(settlement, "PAYMENT_WITHOUT_ORDER_CLAIM_KEY")
    assert not hasattr(settlement, "PAYMENT_ALERT_CLAIM_TTL")


def test_payment_split_poll_keeps_the_statuses_it_records():
    assert hasattr(_payments_module("payment_poll"), "_POLLED_STATUS_RECORDED")
    assert not hasattr(_payments_module("service"), "_POLLED_STATUS_RECORDED")
    assert not hasattr(PaymentSettlementService, "_apply_polled_payment_status")


def test_payment_split_settlement_keeps_only_the_paid_event_rules():
    for name in (
        "settle_paid",
        "handle_payment_succeeded",
        "handle_payment_failed",
        "order_target_for_stripe_intent",
    ):
        assert callable(getattr(PaymentSettlementService, name))
    assert not hasattr(
        PaymentSettlementService, "_order_target_for_stripe_intent"
    )
    assert not hasattr(
        PaymentSettlementService, "_dispatch_shipment_creation_task"
    )


def test_payment_split_tracking_is_a_lifecycle_function():
    parameters = inspect.signature(add_tracking_info).parameters
    assert parameters["auto_update_status"].kind is (
        inspect.Parameter.KEYWORD_ONLY
    )
    assert not hasattr(PaymentSettlementService, "add_tracking_info")
