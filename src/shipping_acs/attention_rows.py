"""The ACS lines of the dashboard's "needs attention" panel: the counts and the rows."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from urllib.parse import urlencode

from django.utils import formats, timezone
from django.utils.translation import gettext_lazy as _

from shipping.interfaces import (
    AttentionRow,
)
from shipping_acs import attention

logger = logging.getLogger(__name__)


def attention_counts(now: datetime) -> dict[str, int]:

    return {
        "stale_shipments": attention.stale_shipments(now).count(),
        "acs_voucher_requests_unknown": (
            attention.voucher_requests_unknown().count()
        ),
        "acs_unrecognised_vouchers": (
            attention.unrecognised_vouchers().count()
        ),
        # One state, however many orders wait behind it: voucher
        # requests held while ACS is failing (``voucher_hold``).
        "acs_voucher_holds": (
            attention.voucher_holds_holding_requests().count()
        ),
        "unremitted_cod": attention.unremitted_cod_shipments(now=now).count(),
        "unattributed_cod_payouts": attention.unattributed_payouts().count(),
    }


def attention_rows(counts: Mapping[str, int]) -> tuple[AttentionRow, ...]:
    rows = [
        AttentionRow(
            "unremitted_cod",
            "payments",
            "danger",
            _("COD cash ACS has not paid out"),
            _("Delivered, and ACS reports no payout"),
            "shipping_acs.AcsShipment",
            urlencode({"attention": "unremitted_cod"}),
        ),
        AttentionRow(
            "unattributed_cod_payouts",
            "help_center",
            "danger",
            _("ACS payouts matching no shipment"),
            _("Money ACS paid out that no shipment explains"),
            "shipping_acs.AcsCodPayout",
            urlencode({"unattributed": "yes"}),
        ),
        AttentionRow(
            "acs_voucher_requests_unknown",
            "help",
            "danger",
            _("ACS voucher requests to check"),
            _("ACS may hold a voucher: adopt it or request again"),
            "shipping_acs.AcsShipment",
            urlencode({"attention": "voucher_unknown"}),
        ),
    ]
    held_since = _voucher_held_since() if counts["acs_voucher_holds"] else None
    if held_since is not None:
        rows.append(
            AttentionRow(
                "acs_voucher_holds",
                "pause_circle",
                "danger",
                _("ACS voucher requests are held"),
                _(
                    "Since %(since)s, because ACS is failing. They are "
                    "sent when it answers again"
                )
                % {
                    "since": formats.date_format(
                        timezone.localtime(held_since),
                        "SHORT_DATETIME_FORMAT",
                    )
                },
                "shipping_acs.AcsVoucherHold",
                urlencode({"in_force": "yes"}),
            )
        )
    rows += [
        AttentionRow(
            "acs_unrecognised_vouchers",
            "qr_code",
            "warning",
            _("ACS vouchers matching no order"),
            _("Named by ACS on a refused pickup list"),
            "shipping_acs.AcsUnrecognisedVoucher",
            urlencode({"resolved": "no"}),
        ),
        AttentionRow(
            "stale_shipments",
            "local_shipping",
            "warning",
            _("Stale ACS shipments"),
            _("No tracking movement, or the voucher was never created"),
            "shipping_acs.AcsShipment",
            urlencode({"attention": "stale"}),
        ),
    ]
    return tuple(rows)


def _voucher_held_since() -> datetime | None:
    """Since when the store's ACS voucher requests are held, or None."""
    return (
        attention.voucher_holds_holding_requests()
        .values_list("started_at", flat=True)
        .first()
    )
