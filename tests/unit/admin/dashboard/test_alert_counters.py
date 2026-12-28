"""The "Needs attention" counters behind the operational alert emails.

A store may switch an alert email off (the ``ops.*`` email types). That is
only safe because the work each email reports stays counted on the
dashboard by the very rule the email uses, so every counter here is
compared with its email's rule, and a switched-off email still shows its count.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from djmoney.money import Money

from admin.dashboard.store import queries, widgets
from emails.models import EmailSwitch
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models.order import AMOUNT_MISMATCH_FLAG, Order
from order.payments.payment_review import PaymentReviewService
from pay_way.factories import PayWayFactory
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import (
    AcsCodPayout,
    AcsShipment,
    AcsUnrecognisedVoucher,
    AcsVoucherHold,
)
from shipping_acs.tasks.cod import (
    _unremitted_cod_rows,
    alert_unremitted_cod_payouts,
)
from shipping_acs.tasks.tracking import check_stale_acs_shipments
from tests.utils.orders import courier_cash_order
from tests.utils.staff import stamp_platform_identity
from user.factories.account import UserAccountFactory

User = get_user_model()

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


@pytest.fixture(autouse=True)
def _operators(open_email_gates):
    cache.clear()
    mail.outbox.clear()
    with patch(
        "emails.recipients.store_operator_addresses",
        return_value=["ops@example.com"],
    ):
        yield


@pytest.fixture(autouse=True)
def _acs_configured():
    with patch("shipping_acs.config.is_configured", return_value=True):
        yield


def _counts() -> dict[str, int]:
    return queries.attention_counts.compute()


def _shipment(*, days_ago: int = 5, **fields):
    defaults = {
        "voucher_no": "9700000001",
        "shipment_state": AcsShipmentState.NEW,
        "last_event_at": timezone.now() - timedelta(days=days_ago),
    }
    defaults.update(fields)
    return AcsShipmentFactory(**defaults)


def _cod_shipment(
    *, days_ago: int, voucher: str, payment: str = PaymentStatus.PENDING
):
    order = courier_cash_order(
        status=OrderStatus.DELIVERED, payment_status=payment
    )
    Order.objects.filter(pk=order.pk).update(
        status_updated_at=timezone.now() - timedelta(days=days_ago)
    )
    return AcsShipmentFactory(
        order=order,
        voucher_no=voucher,
        shipment_state=AcsShipmentState.DELIVERED,
        charge_type=AcsChargeType.COD,
        cod_amount=Money(Decimal("24.48"), "EUR"),
        delivery_date=timezone.now() - timedelta(days=days_ago),
    )


def _payout(voucher: str, **fields):
    return AcsCodPayout.objects.create(
        voucher_no=voucher,
        cod_payment_date=timezone.localdate(),
        cod_amount_total=Money(Decimal("24.48"), "EUR"),
        **fields,
    )


class TestStaleShipments:
    def test_counts_what_the_digest_reports(self):
        _shipment(voucher_no="9700000001")
        _shipment(voucher_no="9700000002", days_ago=40)
        # Not stale: fresh, terminal.
        _shipment(voucher_no="9700000003", days_ago=1)
        _shipment(
            voucher_no="9700000004",
            shipment_state=AcsShipmentState.DELIVERED,
        )
        stranded = AcsShipmentFactory(
            order=courier_cash_order(),
            shipment_state=AcsShipmentState.PENDING_CREATION,
        )
        AcsShipment.objects.filter(pk=stranded.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )

        mail.outbox.clear()
        alerted = check_stale_acs_shipments.run()["alerted"]

        assert alerted == 3
        assert _counts()["stale_shipments"] == alerted

    def test_an_alerted_parcel_stays_counted_until_someone_handles_it(self):
        _shipment(stale_alert_sent=True)

        assert _counts()["stale_shipments"] == 1

    def test_an_unpaid_online_order_is_not_a_stranded_mint(self):
        unpaid = AcsShipmentFactory(
            order=OrderFactory(
                status=OrderStatus.PENDING,
                payment_status=PaymentStatus.PENDING,
                pay_way=PayWayFactory.create_online_payment(),
            ),
            shipment_state=AcsShipmentState.PENDING_CREATION,
        )
        AcsShipment.objects.filter(pk=unpaid.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )

        assert _counts()["stale_shipments"] == 0

    def test_a_switched_off_digest_leaves_the_count(self):
        _shipment()
        EmailSwitch.objects.create(type_key="ops.stale_shipments")
        cache.clear()  # the cached switches predate the row

        mail.outbox.clear()
        check_stale_acs_shipments.run()

        assert mail.outbox == []
        assert _counts()["stale_shipments"] == 1


class TestUnremittedCod:
    def test_counts_what_the_nightly_alert_lists(self):
        _cod_shipment(days_ago=30, voucher="9772892603")
        _cod_shipment(days_ago=20, voucher="9775922531")
        # Remitted, inside the normal lag, paid outside ACS: not owed.
        paid = PaymentStatus.COMPLETED
        _payout(
            _cod_shipment(
                days_ago=30, voucher="9780000001", payment=paid
            ).voucher_no
        )
        _cod_shipment(days_ago=3, voucher="9780000002")
        outside = _cod_shipment(days_ago=30, voucher="9780000003", payment=paid)
        AcsShipment.objects.filter(pk=outside.pk).update(
            cod_received_outside_acs_at=timezone.now()
        )

        mail.outbox.clear()
        listed = alert_unremitted_cod_payouts.run()["unremitted"]

        assert listed == 2
        assert len(_unremitted_cod_rows(10)) == 2
        assert _counts()["cash_not_received"] == 2

    def test_a_switched_off_alert_leaves_the_count(self):
        _cod_shipment(days_ago=30, voucher="9772892603")
        EmailSwitch.objects.create(type_key="ops.unremitted_cod")
        cache.clear()  # the cached switches predate the row

        mail.outbox.clear()
        alert_unremitted_cod_payouts.run()

        assert mail.outbox == []
        assert _counts()["cash_not_received"] == 1


class TestUnattributedPayouts:
    def test_a_recent_payout_for_no_shipment_is_counted(self):
        _payout("2431665832")

        assert _counts()["unattributed_cod_payouts"] == 1

    def test_a_payout_tied_to_a_shipment_is_not(self):
        _payout("9772892603", shipment=_shipment(voucher_no="9772892603"))

        assert _counts()["unattributed_cod_payouts"] == 0

    def test_an_old_orphan_is_still_counted_there_is_no_window(self):
        old = _payout("2417791935")
        AcsCodPayout.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=400)
        )
        _payout("2431665832")

        assert _counts()["unattributed_cod_payouts"] == 2

    def test_a_payout_with_no_readable_voucher_is_counted(self):
        _payout("", row_fingerprint="a" * 64)

        assert _counts()["unattributed_cod_payouts"] == 1

    def test_a_reconciled_payout_is_not(self):
        _payout("2431665832", reconciled_at=timezone.now())
        _payout("", row_fingerprint="b" * 64, reconciled_at=timezone.now())
        _payout("2417791935")

        assert _counts()["unattributed_cod_payouts"] == 1


class TestAcsVoucherChecks:
    """Both ACS voucher alerts are sent once; the counters keep the work
    in sight until staff resolve it, whatever the email switch says."""

    def test_a_voucher_request_of_unknown_outcome_is_counted(self):
        unknown, stranded = (
            _shipment(
                order=courier_cash_order(),
                voucher_no=None,
                shipment_state=AcsShipmentState.PENDING_CREATION,
            )
            for _ in range(2)
        )
        AcsShipment.objects.filter(pk__in=[unknown.pk, stranded.pk]).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        AcsShipment.objects.filter(pk=unknown.pk).update(
            voucher_request_unknown_at=timezone.now()
        )

        counts = _counts()

        assert counts["acs_voucher_requests_unknown"] == 1
        # Not also a "stranded mint": its remedy would re-send it.
        assert counts["stale_shipments"] == 1

    def test_an_unrecognised_voucher_is_counted_until_resolved(self):
        now = timezone.now()
        for voucher, resolved_at in (
            ("7401573174", None),
            ("7401573175", now),
        ):
            AcsUnrecognisedVoucher.objects.create(
                voucher_no=voucher,
                pickup_date=timezone.localdate(),
                first_seen_at=now,
                last_seen_at=now,
                resolved_at=resolved_at,
            )

        assert _counts()["acs_unrecognised_vouchers"] == 1


class TestCanceledStillPaid:
    def _order(self, **fields):
        return OrderFactory(num_order_items=0, **fields)

    def test_counts_canceled_orders_whose_payment_was_not_returned(self):
        self._order(
            status=OrderStatus.CANCELED, payment_status=PaymentStatus.COMPLETED
        )
        self._order(
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.PARTIALLY_REFUNDED,
        )
        self._order(
            status=OrderStatus.CANCELED, payment_status=PaymentStatus.REFUNDED
        )
        self._order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        )

        assert _counts()["canceled_still_paid"] == 2

    def test_cash_that_came_after_a_return_is_counted_here_alone(self):
        self._order(
            status=OrderStatus.RETURNED,
            payment_status=PaymentStatus.CANCELED,
            closed_unpaid_at=timezone.now(),
            overcharged_at=timezone.now(),
        )
        self._order(
            status=OrderStatus.RETURNED,
            payment_status=PaymentStatus.CANCELED,
            closed_unpaid_at=timezone.now(),
        )
        paid_twice = self._order(
            status=OrderStatus.RETURNED,
            payment_status=PaymentStatus.COMPLETED,
            overcharged_at=timezone.now(),
        )

        assert _counts()["canceled_still_paid"] == 1
        assert _counts()["overcharged_orders"] == 1
        assert list(Order.objects.overcharged()) == [paid_twice]

    def test_a_payment_after_cancel_is_counted_until_it_is_refunded(self):
        order = self._order(
            status=OrderStatus.CANCELED, payment_status=PaymentStatus.CANCELED
        )
        assert _counts()["canceled_still_paid"] == 0

        EmailSwitch.objects.create(type_key="ops.payment_after_cancel")
        PaymentReviewService.record_payment_after_cancel(
            order, payment_id="pi_late", payment_method="stripe"
        )

        assert [m for m in mail.outbox if "closed order" in m.subject] == []
        assert _counts()["canceled_still_paid"] == 1

        Order.objects.filter(pk=order.pk).update(
            payment_status=PaymentStatus.REFUNDED
        )
        assert _counts()["canceled_still_paid"] == 0


class TestPaymentsToReview:
    def test_counts_flagged_orders_the_store_has_not_decided(self):
        def flagged(**fields):
            return OrderFactory(
                num_order_items=0,
                metadata={AMOUNT_MISMATCH_FLAG: True},
                **fields,
            )

        flagged(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        flagged(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PARTIALLY_REFUNDED,
        )
        flagged(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.COMPLETED
        )
        flagged(
            status=OrderStatus.CANCELED, payment_status=PaymentStatus.REFUNDED
        )
        OrderFactory(
            num_order_items=0,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )

        assert _counts()["payments_to_review"] == 2


def _superuser():
    return stamp_platform_identity(UserAccountFactory(admin=True))


def _rows() -> dict[str, dict]:
    request = RequestFactory().get("/admin/")
    request.user = _superuser()
    return {
        str(row["label"]): row
        for row in widgets.StoreAttention(request=request).get_context_data()[
            "rows"
        ]
    }


class TestDashboardRows:
    def test_each_counter_is_a_row_that_opens_its_list(self):
        _shipment()
        _cod_shipment(days_ago=30, voucher="9772892603")
        _payout("2431665832")
        OrderFactory(
            num_order_items=0,
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.COMPLETED,
        )
        OrderFactory(
            num_order_items=0,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PARTIALLY_REFUNDED,
            metadata={AMOUNT_MISMATCH_FLAG: True},
        )

        rows = _rows()

        assert rows["Stale ACS shipments"]["href"].endswith("attention=stale")
        assert rows["Cash on delivery not received"]["href"].endswith(
            "/admin/order/order/?cash_on_delivery=not_received"
        )
        assert rows["ACS payouts matching no shipment"]["href"].endswith(
            "unattributed=yes"
        )
        assert rows["Closed orders to refund"]["href"].endswith(
            "refund_owed=yes"
        )
        assert rows["Payments to review"]["href"].endswith("payment_review=yes")

    def test_nothing_waiting_draws_no_row(self):
        labels = set(_rows())

        assert not labels & {
            "Stale ACS shipments",
            "Cash on delivery not received",
            "ACS payouts matching no shipment",
            "Closed orders to refund",
            "Payments to review",
        }


@pytest.fixture
def client():
    user = User.objects.create_superuser(
        username="boss", email="boss@example.com", password="x"
    )
    client = Client()
    client.force_login(
        user, backend="tenant.auth_backends.PlatformStaffBackend"
    )
    return client


def _listed(client, url_name: str, query: str) -> set[int]:
    response = client.get(f"{reverse(url_name)}?{query}")
    assert response.status_code == 200
    return {row.pk for row in response.context["cl"].result_list}


class TestTheListsTheRowsOpen:
    def test_the_shipment_list_shows_exactly_what_was_counted(self, client):
        stale = _shipment(voucher_no="9700000001")
        _shipment(voucher_no="9700000002", days_ago=1)

        changelist = "admin:shipping_acs_acsshipment_changelist"

        assert _listed(client, changelist, "attention=stale") == {stale.pk}

    def test_the_lists_of_voucher_checks_show_exactly_what_was_counted(
        self, client
    ):
        unknown = _shipment(
            voucher_no=None, shipment_state=AcsShipmentState.PENDING_CREATION
        )
        AcsShipment.objects.filter(pk=unknown.pk).update(
            voucher_request_unknown_at=timezone.now()
        )
        now = timezone.now()
        open_voucher = AcsUnrecognisedVoucher.objects.create(
            voucher_no="7401573174",
            pickup_date=timezone.localdate(),
            first_seen_at=now,
            last_seen_at=now,
        )

        assert _listed(
            client,
            "admin:shipping_acs_acsshipment_changelist",
            "attention=voucher_unknown",
        ) == {unknown.pk}
        assert _listed(
            client,
            "admin:shipping_acs_acsunrecognisedvoucher_changelist",
            "resolved=no",
        ) == {open_voucher.pk}

    def test_the_payout_list_shows_exactly_what_was_counted(self, client):
        unknown = _payout("2431665832")
        unreadable = _payout("", row_fingerprint="c" * 64)
        old = _payout("2417791935")
        AcsCodPayout.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=400)
        )
        _payout("2400000001", reconciled_at=timezone.now())
        _payout("9772892603", shipment=_shipment(voucher_no="9772892603"))

        listed = _listed(
            client,
            "admin:shipping_acs_acscodpayout_changelist",
            "unattributed=yes",
        )

        assert listed == {unknown.pk, unreadable.pk, old.pk}
        assert len(listed) == _counts()["unattributed_cod_payouts"]

    def test_the_payout_list_filters_by_reconciliation(self, client):
        open_payout = _payout("2431665832")
        done = _payout("2417791935", reconciled_at=timezone.now())
        changelist = "admin:shipping_acs_acscodpayout_changelist"

        assert _listed(client, changelist, "reconciled=yes") == {done.pk}
        assert _listed(client, changelist, "reconciled=no") == {open_payout.pk}


class TestAcsVoucherHold:
    """Voucher requests held while ACS is failing are ONE state on the
    dashboard, whatever the number of orders that wait (#631)."""

    @staticmethod
    def _hold(**fields):
        now = timezone.now()
        return AcsVoucherHold.objects.create(
            started_at=now, last_failure_at=now, **fields
        )

    def test_a_hold_is_counted_while_it_is_in_force(self):
        hold = self._hold(reason="ACS server error 502")

        assert _counts()["acs_voucher_holds"] == 1

        AcsVoucherHold.objects.filter(pk=hold.pk).update(
            ended_at=timezone.now()
        )

        assert _counts()["acs_voucher_holds"] == 0

    def test_the_row_says_since_when_and_opens_the_hold(self):
        hold = self._hold()
        for _ in range(3):
            _shipment(
                voucher_no=None,
                shipment_state=AcsShipmentState.PENDING_CREATION,
                voucher_request_held_at=timezone.now(),
            )

        rows = _rows()

        row = rows["ACS voucher requests are held"]
        since = date_format(
            timezone.localtime(hold.started_at), "SHORT_DATETIME_FORMAT"
        )
        assert since in str(row["detail"])
        # One state, not one per waiting order.
        assert row["count"] == "1"
        assert row["href"].endswith("in_force=yes")

    def test_no_hold_draws_no_row(self):
        self._hold(ended_at=timezone.now())

        assert "ACS voucher requests are held" not in _rows()

    def test_a_hold_with_nothing_left_to_send_stops_asking_for_attention(
        self,
    ):
        """ACS answered a read and no request waits (staff canceled the
        orders, or ACS refused them): the hold stays in force so the next
        order's request goes alone, but nothing is held and nobody has
        anything to do, so it is not a row."""
        self._hold(trial_allowed_at=timezone.now())

        assert _counts()["acs_voucher_holds"] == 0
        assert "ACS voucher requests are held" not in _rows()

        _shipment(
            voucher_no=None,
            shipment_state=AcsShipmentState.PENDING_CREATION,
            order=courier_cash_order(status=OrderStatus.PENDING),
            voucher_request_held_at=timezone.now(),
        )

        assert _counts()["acs_voucher_holds"] == 1
        assert "ACS voucher requests are held" in _rows()

    def test_the_lists_show_exactly_what_was_counted(self, client):
        hold = self._hold()
        self._hold(ended_at=timezone.now())
        held = _shipment(
            voucher_no=None,
            shipment_state=AcsShipmentState.PENDING_CREATION,
            voucher_request_held_at=timezone.now(),
        )
        _shipment(voucher_no="9700000009")

        assert _listed(
            client,
            "admin:shipping_acs_acsvoucherhold_changelist",
            "in_force=yes",
        ) == {hold.pk}
        assert _listed(
            client,
            "admin:shipping_acs_acsshipment_changelist",
            "attention=voucher_held",
        ) == {held.pk}
