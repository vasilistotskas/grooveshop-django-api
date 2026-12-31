"""The order's "Invoicing & myDATA" actions and its Receipt card.

Retail receipts are issued through a fiscal device (ΦΗΜ) or a licensed
provider (ν.4308/2014 art. 12 §8, §10); the platform issues them over the
myDATA ERP channel only for a store that records its ΦΗΜ exemption
(``MyDataConfig.is_ready``). Every other store issues its receipts outside
the platform, so the order page offers no myDATA action, refuses a forged
one, and its Receipt card says where the receipt comes from.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import Mock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import PermissionDenied
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from order.accounting.invoicing import (
    generate_invoice,
)
from order.admin.order import OrderAdmin
from order.admin.retail_credit import RetailCreditAdmin
from order.admin.return_receipt import ReturnReceiptAdmin
from order.enum.status import OrderStatus
from order.factories import OrderFactory
from order.models.history import OrderHistory
from order.models.invoice import Invoice, InvoiceCounter, MyDataStatus
from order.models.order import Order
from order.models.retail_credit import CreditReason, RetailCredit
from order.models.return_receipt import ReturnReceipt
from order.tasks.returns import issue_return_receipt
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tests.utils.mydata import issuable, mydata_enabled, registered
from tests.utils.staff import (
    bind_store_tenant,
    stamp_platform_identity,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

RETAIL_DOCUMENT_ACTIONS = (
    "issue_receipt_now",
    "regenerate_invoice",
    "send_invoice_to_mydata_now",
    "issue_credit_documents_now",
    "record_returned_parcel",
    "cancel_mydata_invoice_now",
)


#: What the confirmation dialog posts besides the CSRF token a browser adds
#: (Unfold's ``BaseDialogForm`` requires it); a POST without it shows the
#: dialog again.
CONFIRMED = {"_form_submitted": "on"}


@pytest.fixture
def order_admin():
    return OrderAdmin(Order, AdminSite())


@pytest.fixture
def staff_user():
    return UserAccountFactory(is_staff=True, is_superuser=True)


def _request(staff_user):
    request = RequestFactory().post("/admin/order/order/", CONFIRMED)
    request.user = staff_user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def _messages(request) -> list[str]:
    return [str(m) for m in get_messages(request)]


def _shipped_order():
    return issuable(OrderFactory(status=OrderStatus.PROCESSING))


class TestThePermission:
    def test_a_store_that_issues_outside_the_platform_has_none(
        self, order_admin, staff_user
    ):
        order = _shipped_order()

        assert not order_admin.has_issuing_permission(
            _request(staff_user), object_id=order.pk
        )

    def test_a_store_the_platform_issues_for_has_it(
        self, order_admin, staff_user
    ):
        order = _shipped_order()

        with mydata_enabled(auto_submit=False):
            assert order_admin.has_issuing_permission(
                _request(staff_user), object_id=order.pk
            )

    def test_every_action_asks_for_it(self, order_admin):
        for name in RETAIL_DOCUMENT_ACTIONS:
            method = getattr(OrderAdmin, name)
            assert "issuing" in method.allowed_permissions, name

    @pytest.mark.parametrize("name", RETAIL_DOCUMENT_ACTIONS)
    def test_a_forged_request_is_refused_and_creates_nothing(
        self, order_admin, staff_user, name
    ):
        order = _shipped_order()
        counters = list(InvoiceCounter.objects.values_list("next_number"))

        with pytest.raises(PermissionDenied):
            getattr(order_admin, name)(_request(staff_user), object_id=order.pk)

        assert not Invoice.objects.filter(order=order).exists()
        assert list(InvoiceCounter.objects.values_list("next_number")) == (
            counters
        )


class TestRegenerate:
    def test_an_order_without_a_receipt_has_nothing_to_regenerate(
        self, order_admin, staff_user
    ):
        """Regenerating re-renders a receipt; it never issues one, so no
        number is allocated for an order that has none."""
        order = _shipped_order()
        request = _request(staff_user)

        with mydata_enabled(auto_submit=False):
            order_admin.regenerate_invoice(request, object_id=order.pk)

        assert not Invoice.objects.filter(order=order).exists()
        assert not InvoiceCounter.objects.exists()
        assert _messages(request) == [
            f"Order #{order.pk} has no receipt to regenerate."
        ]


class TestRecordReturnedParcel:
    """ "Record returned parcel (myDATA)": the return receipt (10.2) of an
    undelivered parcel, by staff (#1103)."""

    @pytest.fixture(autouse=True)
    def _in_force(self, settings):
        settings.MYDATA_RETURN_RECEIPTS_FROM = date(2020, 1, 1)

    @staticmethod
    def _order(status=OrderStatus.RETURNED, *, movement=True):
        order = _shipped_order()
        Order.objects.filter(pk=order.pk).update(status=status)
        invoice = registered(
            Invoice.objects.create(
                order=order,
                invoice_number="INV-2027-000001",
                movement={"goods": []} if movement else {},
            )
        )
        return order, invoice

    def _press(self, order_admin, staff_user, order):
        request = _request(staff_user)
        with (
            mydata_enabled(auto_submit=False),
            patch(
                "order.admin.order_fiscal_actions.issue_return_receipt"
            ) as task,
        ):
            order_admin.record_returned_parcel(request, object_id=order.pk)
        return task.delay, _messages(request)

    def test_a_returned_order_is_scheduled(self, order_admin, staff_user):
        order, _invoice = self._order()

        delay, messages = self._press(order_admin, staff_user, order)

        delay.assert_called_once_with(order.pk, by_staff=True)
        assert messages == [
            (
                f"Scheduled the return receipt for order #{order.pk}. Its myDATA "
                "status appears under Return Receipts."
            )
        ]

    def test_a_canceled_order_is_scheduled(self, order_admin, staff_user):
        """Its parcel could not be stopped, and it cannot be marked as
        returned."""
        order, _invoice = self._order(OrderStatus.CANCELED)

        delay, _shown = self._press(order_admin, staff_user, order)

        delay.assert_called_once_with(order.pk, by_staff=True)

    @pytest.mark.parametrize("held", [True, False])
    def test_one_left_to_staff_is_scheduled_though_its_movement_is_closed(
        self, order_admin, staff_user, held
    ):
        """The order's note tells staff to press this when it stands
        (``open_cancel.hold_for_staff``)."""
        order, invoice = self._order()
        now = timezone.now()
        returned = ReturnReceipt.objects.create(
            order=order,
            invoice=invoice,
            return_number="RET-2027-000001",
            issue_date=now.date(),
            mydata_mark=9,
            mydata_status=MyDataStatus.CONFIRMED,
            movement_closed_at=now,
            mydata_cancel_unanswered_at=now if held else None,
            cancel_held_for_staff_at=now if held else None,
        )

        delay, messages = self._press(order_admin, staff_user, order)

        assert delay.called is held
        assert ("There is nothing left to do." in messages[0]) is not held

        with mydata_enabled(auto_submit=False):
            assert issue_return_receipt(order.pk, by_staff=True) == returned.pk
        returned.refresh_from_db()
        assert returned.has_open_cancel() is False

    def test_an_order_not_marked_as_returned_is_refused(
        self, order_admin, staff_user
    ):
        order, _invoice = self._order(OrderStatus.SHIPPED)

        delay, messages = self._press(order_admin, staff_user, order)

        delay.assert_not_called()
        assert messages == [
            (
                f"The parcel of order #{order.pk} has not come back. Mark the "
                "order as returned once the parcel is in the store."
            )
        ]

    def test_a_return_after_the_delivery_is_refused(
        self, order_admin, staff_user
    ):
        order, _invoice = self._order()
        OrderHistory.log_status_change(
            order=order,
            previous_status=OrderStatus.SHIPPED,
            new_status=OrderStatus.DELIVERED,
        )

        delay, messages = self._press(order_admin, staff_user, order)

        delay.assert_not_called()
        assert messages == [
            (
                f"The parcel of order #{order.pk} was delivered. Goods returned "
                "after the delivery need no return receipt: the refund issues "
                "the credit document."
            )
        ]

    def test_a_receipt_without_movement_is_refused(
        self, order_admin, staff_user
    ):
        order, _invoice = self._order(movement=False)

        delay, messages = self._press(order_admin, staff_user, order)

        delay.assert_not_called()
        assert messages == [
            (
                f"Order #{order.pk} has no receipt with movement of goods "
                "registered in myDATA, so there is no movement to return."
            )
        ]

    def test_before_the_duty_starts_it_is_refused(
        self, order_admin, staff_user, settings
    ):
        settings.MYDATA_RETURN_RECEIPTS_FROM = date(2999, 1, 1)
        order, _invoice = self._order()

        delay, messages = self._press(order_admin, staff_user, order)

        delay.assert_not_called()
        assert messages == [
            (
                "Returned parcels are recorded in myDATA from Jan. 1, 2999, "
                "when the law starts to ask for it."
            )
        ]

    @pytest.mark.parametrize("closed", [True, False])
    def test_one_it_has_is_taken_up_until_its_movement_is_closed(
        self, order_admin, staff_user, closed
    ):
        order, invoice = self._order()
        ReturnReceipt.objects.create(
            order=order,
            invoice=invoice,
            return_number="RET-2027-000001",
            movement_closed_at=timezone.now() if closed else None,
        )

        delay, messages = self._press(order_admin, staff_user, order)

        assert delay.called is not closed
        if closed:
            assert messages == [
                (
                    "Return receipt RET-2027-000001 is registered in myDATA and "
                    "its movement is closed. There is nothing left to do."
                )
            ]


def _platform_client() -> Client:
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


class TestTheReturnReceiptRegister:
    def test_it_lists_what_needs_a_look_and_edits_nothing(self):
        client = _platform_client()
        receipts = {}
        for number, code in (("1", "829"), ("2", "828")):
            order = OrderFactory(num_order_items=0)
            receipts[code] = ReturnReceipt.objects.create(
                order=order,
                invoice=Invoice.objects.create(
                    order=order, invoice_number=f"INV-2027-00000{number}"
                ),
                return_number=f"RET-2027-00000{number}",
                mydata_status=MyDataStatus.CONFIRMED,
                mydata_mark=400000000000100 + int(number),
                mydata_cancellation_mark=900000000000000 + int(number),
                mydata_qr_url="https://www1.aade.gr/mydata/qr/1103",
                mydata_confirmed_at=timezone.now(),
                movement_close_code=code,
            )

        with mydata_enabled():
            listed = client.get(
                reverse("admin:order_returnreceipt_changelist"),
                {"movement": "to_check"},
            )
            page = client.get(
                reverse(
                    "admin:order_returnreceipt_change",
                    args=[receipts["829"].pk],
                )
            )

        assert listed.status_code == 200
        assert list(listed.context["cl"].queryset) == [receipts["829"]]
        assert page.status_code == 200
        assert b'name="_save"' not in page.content
        html = page.content.decode()
        assert "900000000000001" in html
        # The movement is "Open"; the link to AADE's page says what it does.
        assert "View in myDATA" in html

    @pytest.mark.parametrize(
        ("status", "label"),
        [
            (MyDataStatus.CONFIRMED, "Open"),
            (MyDataStatus.REJECTED, None),
            (MyDataStatus.CANCELED, None),
        ],
    )
    def test_only_a_registered_one_has_an_open_movement(self, status, label):
        """The rows its "Open" filter lists."""
        shown = ReturnReceiptAdmin(ReturnReceipt, AdminSite()).movement_label(
            ReturnReceipt(mydata_status=status)
        )

        assert (shown and str(shown[1])) == label

    def test_the_order_list_shows_the_ones_owed(self):
        order = OrderFactory(num_order_items=0)
        with mydata_enabled(auto_submit=False):
            listed = _platform_client().get(
                reverse("admin:order_order_changelist"),
                {"return_receipt": "owed"},
            )

        assert listed.status_code == 200
        assert order not in listed.context["cl"].queryset


class TestCancelAReturnReceiptInMyData:
    """ "Cancel in myDATA (issued in error)" on a return receipt's own page:
    the same rules as a credit document's."""

    @pytest.fixture
    def tenant(self):
        tenant = store_tenant("return_cancel")
        previous = bind_store_tenant(tenant)
        yield tenant
        unbind_store_tenant(previous)

    @staticmethod
    def _receipt(**fields) -> ReturnReceipt:
        order = _shipped_order()
        return ReturnReceipt.objects.create(
            order=order,
            invoice=Invoice.objects.create(
                order=order, invoice_number="INV-2027-000001"
            ),
            return_number="RET-2027-000001",
            **{
                "mydata_status": MyDataStatus.CONFIRMED,
                "mydata_mark": 400000000001103,
            }
            | fields,
        )

    @staticmethod
    def _press(tenant, receipt, *, ready=True):
        """The answer to a confirmed press by the store's staff, the messages
        it leaves and the task's mock."""
        client = Client(raise_request_exception=False)
        client.force_login(
            store_staff(tenant, role=TenantMembershipRole.STAFF),
            backend=PLATFORM_STAFF_BACKEND_PATH,
        )
        with (
            mydata_enabled(ready=ready),
            patch("order.admin.return_receipt.cancel_mydata_return") as task,
        ):
            response = client.post(
                reverse(
                    "admin:order_returnreceipt_cancel_in_mydata",
                    args=[receipt.pk],
                ),
                CONFIRMED,
            )
        return response, _messages(response.wsgi_request), task.delay

    def test_a_registered_one_is_scheduled(self, tenant):
        receipt = self._receipt()

        response, messages, cancel = self._press(tenant, receipt)

        assert response.status_code == 200
        cancel.assert_called_once_with(receipt.pk)
        assert messages == [
            (
                "Scheduled myDATA cancellation for return receipt "
                "RET-2027-000001 (MARK 400000000001103)."
            )
        ]

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            (
                {"mydata_status": MyDataStatus.CANCELED},
                "Return receipt RET-2027-000001 is already canceled in myDATA.",
            ),
            (
                {"mydata_status": MyDataStatus.REJECTED, "mydata_mark": None},
                (
                    "Return receipt RET-2027-000001 has no myDATA MARK - "
                    "nothing to cancel."
                ),
            ),
        ],
        ids=["canceled", "never-registered"],
    )
    def test_one_with_nothing_to_cancel_is_refused(
        self, tenant, fields, message
    ):
        _response, messages, cancel = self._press(
            tenant, self._receipt(**fields)
        )

        cancel.assert_not_called()
        assert messages == [message]

    def test_refused_where_the_store_issues_outside_the_platform(self, tenant):
        response, _shown, cancel = self._press(
            tenant, self._receipt(), ready=False
        )

        assert response.status_code == 403
        cancel.assert_not_called()


class TestTheOrderPage:
    @pytest.fixture
    def client(self):
        client = Client()
        client.force_login(
            UserAccountFactory(admin=True),
            backend="tenant.auth_backends.PlatformStaffBackend",
        )
        return client

    def _page(self, client, order) -> str:
        response = client.get(
            reverse("admin:order_order_change", args=[order.pk])
        )
        assert response.status_code == 200
        return response.content.decode()

    def test_no_myDATA_action_and_the_card_says_why(self, client):
        order = _shipped_order()

        html = self._page(client, order)

        for name in RETAIL_DOCUMENT_ACTIONS:
            assert name not in html, name
        assert "Invoicing &amp; myDATA" not in html
        assert "Issued by the store outside the platform" in html

    def test_a_store_the_platform_issues_for_gets_the_actions(self, client):
        order = _shipped_order()

        with mydata_enabled(auto_submit=False):
            html = self._page(client, order)

        for name in RETAIL_DOCUMENT_ACTIONS:
            assert name in html, name
        assert "Issued by the store outside the platform" not in html


class TestCancelACreditInMyData:
    """ "Cancel in myDATA (issued in error)" on a credit document's own
    page (#653). The register refuses ``change`` to everyone, so while the
    action asked for it nobody was offered it, a superuser included. It
    asks for the store's own permission on credit documents, and only
    where the platform issues the store's documents, like the order's
    "Cancel receipt in myDATA". One credit at a time: a cancellation at
    AADE cannot be undone, so no selection can cancel a batch."""

    @pytest.fixture
    def tenant(self):
        tenant = store_tenant("credit_cancel")
        previous = bind_store_tenant(tenant)
        yield tenant
        unbind_store_tenant(previous)

    @staticmethod
    def _credit(*, mark=400000000000002, status=None, number="CRD-2026-000001"):

        order = _shipped_order()
        with mydata_enabled(auto_submit=False):
            invoice = registered(generate_invoice(order))
        type(invoice).objects.filter(pk=invoice.pk).update(
            mydata_mark=500000000000000 + order.pk
        )
        credit = RetailCredit.objects.create(
            order=order,
            invoice=invoice,
            reason=CreditReason.SETTLEMENT,
            credit_number=number,
            issue_date=date(2026, 3, 20),
            mydata_mark=mark,
        )
        if status is not None:
            RetailCredit.objects.filter(pk=credit.pk).update(
                mydata_status=status
            )
            credit.refresh_from_db()
        return credit

    @staticmethod
    def _client(user) -> Client:

        client = Client(raise_request_exception=False)
        client.force_login(user, backend=PLATFORM_STAFF_BACKEND_PATH)
        return client

    @staticmethod
    def _url(credit) -> str:
        return reverse(
            "admin:order_retailcredit_cancel_in_mydata", args=[credit.pk]
        )

    def _post(self, tenant, role, credit, *, ready=True):

        client = self._client(store_staff(tenant, role=role))
        with (
            mydata_enabled(ready=ready),
            patch("order.tasks.mydata.cancel_mydata_credit.delay") as cancel,
        ):
            response = client.post(self._url(credit), CONFIRMED)
        return response, cancel

    @pytest.mark.parametrize(
        "role", [TenantMembershipRole.STAFF, TenantMembershipRole.ADMIN]
    )
    def test_a_store_role_schedules_the_cancel_of_a_registered_credit(
        self, tenant, role
    ):
        credit = self._credit()

        response, cancel = self._post(tenant, role, credit)

        assert response.status_code == 200
        cancel.assert_called_once_with(credit.pk)

    def test_the_success_message_names_the_credit(self, tenant):
        credit = self._credit()
        client = self._client(
            store_staff(tenant, role=TenantMembershipRole.STAFF)
        )

        with (
            mydata_enabled(),
            patch("order.tasks.mydata.cancel_mydata_credit.delay"),
        ):
            client.post(self._url(credit), CONFIRMED)
            response = client.get(
                reverse("admin:order_retailcredit_change", args=[credit.pk])
            )

        assert [str(m) for m in response.context["messages"]] == [
            (
                "Scheduled myDATA cancellation for credit document "
                f"{credit.credit_number} (MARK {credit.mydata_mark})."
            )
        ]

    def test_no_bulk_action_is_left_on_the_changelist(self, tenant):

        user = store_staff(tenant, role=TenantMembershipRole.ADMIN)

        with mydata_enabled():
            actions = RetailCreditAdmin(RetailCredit, AdminSite()).get_actions(
                _request(user)
            )

        assert "cancel_in_mydata" not in actions

    def test_staff_without_a_role_in_the_store_is_refused(self, tenant):

        credit = self._credit()
        outsider = stamp_platform_identity(UserAccountFactory(is_staff=True))
        model_admin = RetailCreditAdmin(RetailCredit, AdminSite())

        with mydata_enabled():
            assert not model_admin.has_cancel_in_mydata_permission(
                _request(outsider), str(credit.pk)
            )
            assert model_admin.has_cancel_in_mydata_permission(
                _request(store_staff(tenant)), str(credit.pk)
            )

    def test_refused_where_the_store_issues_outside_the_platform(self, tenant):
        credit = self._credit()

        response, cancel = self._post(
            tenant, TenantMembershipRole.ADMIN, credit, ready=False
        )

        assert response.status_code == 403
        cancel.assert_not_called()

    def _refusal(self, tenant, credit) -> tuple[list[str], Mock]:
        """The messages a confirmed POST for *credit* leaves, and the task
        mock."""

        client = self._client(
            store_staff(tenant, role=TenantMembershipRole.STAFF)
        )
        with (
            mydata_enabled(),
            patch("order.tasks.mydata.cancel_mydata_credit.delay") as cancel,
        ):
            client.post(self._url(credit), CONFIRMED)
            page = client.get(
                reverse("admin:order_retailcredit_change", args=[credit.pk])
            )
        return [str(m) for m in page.context["messages"]], cancel

    def test_a_credit_with_no_mark_is_refused_with_a_message(self, tenant):
        credit = self._credit(mark=None)

        messages, cancel = self._refusal(tenant, credit)

        cancel.assert_not_called()
        assert messages == [
            (
                f"Credit document {credit.credit_number} has no myDATA MARK "
                "- nothing to cancel."
            )
        ]

    def test_an_already_canceled_credit_is_refused_with_a_message(self, tenant):

        credit = self._credit(status=MyDataStatus.CANCELED)

        messages, cancel = self._refusal(tenant, credit)

        cancel.assert_not_called()
        assert messages == [
            (
                f"Credit document {credit.credit_number} is already "
                "canceled in myDATA."
            )
        ]

    def test_a_get_shows_the_confirmation_and_queues_nothing(self, tenant):

        credit = self._credit()
        client = self._client(
            store_staff(tenant, role=TenantMembershipRole.STAFF)
        )

        with (
            mydata_enabled(),
            patch("order.tasks.mydata.cancel_mydata_credit.delay") as cancel,
        ):
            response = client.get(self._url(credit))

        assert response.status_code == 200
        assert "It cannot be undone" in response.content.decode()
        cancel.assert_not_called()

    def test_a_post_without_the_csrf_token_is_refused(self, tenant):

        credit = self._credit()
        client = Client(enforce_csrf_checks=True)
        client.force_login(
            store_staff(tenant, role=TenantMembershipRole.STAFF),
            backend=PLATFORM_STAFF_BACKEND_PATH,
        )

        with (
            mydata_enabled(),
            patch("order.tasks.mydata.cancel_mydata_credit.delay") as cancel,
        ):
            response = client.post(self._url(credit), CONFIRMED)

        assert response.status_code == 403
        cancel.assert_not_called()


class TestCancelAReceiptInMyData:
    """The order's "Cancel receipt in myDATA" confirms through a dialog
    too: a link that cancelled at AADE on a plain GET could not be undone
    and had no CSRF check."""

    @pytest.fixture
    def tenant(self):
        tenant = store_tenant("receipt_cancel")
        previous = bind_store_tenant(tenant)
        yield tenant
        unbind_store_tenant(previous)

    @staticmethod
    def _order():

        order = _shipped_order()
        with mydata_enabled(auto_submit=False):
            registered(generate_invoice(order))
        return order

    @staticmethod
    def _client(tenant, *, csrf=False) -> Client:

        client = Client(enforce_csrf_checks=csrf)
        client.force_login(
            store_staff(tenant, role=TenantMembershipRole.STAFF),
            backend=PLATFORM_STAFF_BACKEND_PATH,
        )
        return client

    @staticmethod
    def _url(order) -> str:
        return reverse(
            "admin:order_order_cancel_mydata_invoice_now", args=[order.pk]
        )

    def test_a_get_shows_the_confirmation_and_queues_nothing(self, tenant):

        order = self._order()

        with (
            mydata_enabled(),
            patch("order.tasks.mydata.cancel_mydata_invoice.delay") as cancel,
        ):
            response = self._client(tenant).get(self._url(order))

        assert response.status_code == 200
        page = response.content.decode()
        assert "It cannot be undone" in page
        assert f"Receipt {order.invoice.invoice_number}, " in page
        assert response.context["form"]["receipt"].value() == order.invoice.pk
        cancel.assert_not_called()

    def test_the_confirmed_post_queues_exactly_one_cancel(self, tenant):

        order = self._order()

        with (
            mydata_enabled(),
            patch("order.tasks.mydata.cancel_mydata_invoice.delay") as cancel,
        ):
            response = self._client(tenant).post(
                self._url(order), {**CONFIRMED, "receipt": order.invoice.pk}
            )

        assert response.status_code == 200
        assert response["HX-Redirect"] == reverse(
            "admin:order_order_change", args=[order.pk]
        )
        cancel.assert_called_once_with(receipt_id=order.invoice.pk)

    def test_a_live_return_receipt_is_canceled_first(self, tenant):
        order = self._order()
        ReturnReceipt.objects.create(
            order=order,
            invoice=Invoice.objects.get(order=order),
            return_number="RET-2027-000001",
            mydata_status=MyDataStatus.CONFIRMED,
            mydata_mark=400000000001103,
        )

        with (
            mydata_enabled(),
            patch("order.tasks.mydata.cancel_mydata_invoice.delay") as cancel,
        ):
            response = self._client(tenant).post(
                self._url(order), {**CONFIRMED, "receipt": order.invoice.pk}
            )

        cancel.assert_not_called()
        assert _messages(response.wsgi_request) == [
            (
                "In force in myDATA for the receipt: return receipt "
                "RET-2027-000001. Cancel that there first, from its own page."
            )
        ]

    def test_a_post_without_the_csrf_token_is_refused(self, tenant):

        order = self._order()

        with (
            mydata_enabled(),
            patch("order.tasks.mydata.cancel_mydata_invoice.delay") as cancel,
        ):
            response = self._client(tenant, csrf=True).post(
                self._url(order), CONFIRMED
            )

        assert response.status_code == 403
        cancel.assert_not_called()
