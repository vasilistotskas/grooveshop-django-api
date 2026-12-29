"""The order admin's receipt and myDATA actions."""

import logging

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.utils.translation import gettext_lazy as _
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.enums import ActionVariant

from admin.responses import hx_redirect
from order.accounting import open_cancel
from order.accounting.invoicing import generate_invoice
from order.accounting.receipt_rules import (
    ReceiptNotIssuable,
    canceled_reason,
)
from order.accounting.return_documents import return_receipt_refusal
from order.admin.order_helpers import OrderAdminHelpers
from order.admin.receipt_form import ShownReceiptForm
from order.models.invoice import MyDataStatus
from order.models.order import Order
from order.models.return_receipt import ReturnReceipt
from order.tasks.credit_receipts import (
    another_receipt,
    issue_credits_for_staff,
)
from order.tasks.mydata import cancel_mydata_invoice, send_invoice_to_mydata
from order.tasks.receipts import issue_receipt_for_staff
from order.tasks.returns import issue_return_receipt

logger = logging.getLogger(__name__)


class OrderFiscalActionsMixin(OrderAdminHelpers):
    """The order admin's receipt and myDATA actions."""

    def has_issuing_permission(self, request, object_id=None):
        """The "Invoicing & myDATA" actions exist only for a store whose
        retail receipts the platform can ISSUE (``MyDataConfig.is_ready``:
        enabled, environment, FHM ground, credentials). Any other store
        issues them outside the platform, so the actions are hidden and
        refused. Whether the receipt pages are SHOWN is the weaker
        ``retail_documents`` feature (``MYDATA_ENABLED``,
        ``admin.features``): a store that switched myDATA on but is not
        ready still sees where its receipts will appear."""
        return self._issues_receipts(request)

    @action(
        description=_("Issue receipt (myDATA)"),
        variant=ActionVariant.PRIMARY,
        icon="receipt_long",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Issue the receipt"),
            description=_(
                "Generates the order's retail receipt, registers it with AADE and "
                "emails it to the customer. Issue a missing receipt at shipment "
                "or before pickup if it declares the movement. If you canceled "
                "the previous receipt in myDATA, the new one is dated today "
                "and leaves out what was paid back."
            ),
        ),
    )
    def issue_receipt_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Issue the order's retail receipt now (generate, register with
        AADE, email).

        The platform issues it by itself when the order ships while
        ``MYDATA_AUTO_SUBMIT`` is on; this is for a store that issues by
        hand, for an order whose receipt never got a row (a failure
        before it was created), and for one whose receipt was canceled in
        myDATA, which only this replaces
        (``order.tasks.receipts.issue_receipt_for_staff``). An order that has
        its receipt is not issued a second one.
        """

        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        if (
            why := issue_receipt_for_staff(order, user=request.user)
        ) is not None:
            messages.warning(request, why)
            return hx_redirect(self._order_change_url(object_id))
        messages.success(
            request,
            _("Scheduled the receipt for order #%(order_id)s.")
            % {"order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Issue credit documents (myDATA)"),
        variant=ActionVariant.PRIMARY,
        icon="receipt",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Issue the credit documents"),
            description=_(
                "Issues the retail credit documents this order owes and sends to "
                "AADE any that it has not registered. Nothing is issued before the "
                "receipt is registered. If the order's history says that it is not "
                "known whether a document of it is canceled in myDATA, this says "
                "that it stands: check with your accountant first."
            ),
            form_class=ShownReceiptForm,
        ),
    )
    def issue_credit_documents_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Issue the retail credit documents the order owes, and resubmit
        any that AADE has not registered.

        Automatic while ``MYDATA_AUTO_SUBMIT`` is on (one per refund, once
        the receipt is registered); this is for a store that issues by
        hand and for a credit that was refused or never answered. Of a
        document that was left to staff because nobody could learn whether
        myDATA canceled it, it says that it stands
        (``order.tasks.credit_receipts.issue_credits_for_staff``).
        """

        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        if (
            why := issue_credits_for_staff(
                order, receipt_id=form.cleaned_data["receipt"]
            )
        ) is not None:
            messages.warning(request, why)
            return hx_redirect(self._order_change_url(object_id))
        messages.success(
            request,
            _(
                "Scheduled the credit documents for order #%(order_id)s. "
                "Nothing is issued before the receipt is registered with "
                "AADE."
            )
            % {"order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Record returned parcel (myDATA)"),
        variant=ActionVariant.PRIMARY,
        icon="assignment_return",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Record the returned parcel"),
            description=_(
                "Only once the undelivered parcel is back in the store. Sends "
                "AADE the return receipt (10.2) of its goods and closes their "
                "movement. It moves no money: the refund and its credit "
                "document are separate."
            ),
        ),
    )
    def record_returned_parcel(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Issue the return receipt of the order's undelivered parcel, and
        take up what AADE refused or did not answer of one it has.

        Automatic while ``MYDATA_AUTO_SUBMIT`` is on, when the carrier
        reports the parcel back or the order is marked as returned; this is
        for a store that issues by hand, for a parcel its carrier did not
        report back, after a cancel in myDATA, and for a refusal once it is
        dealt with.
        """
        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        invoice = order.invoice
        existing = ReturnReceipt.objects.live().filter(order=order).first()
        if existing is None:
            refusal = return_receipt_refusal(order, invoice, by_staff=True)
            if refusal is not None:
                messages.warning(request, refusal)
                return hx_redirect(self._order_change_url(object_id))
        elif (
            existing.movement_closed_at is not None
            and existing.cancel_held_for_staff_at is None
        ):
            messages.info(
                request,
                _(
                    "Return receipt %(number)s is registered in myDATA and "
                    "its movement is closed. There is nothing left to do."
                )
                % {"number": existing.return_number},
            )
            return hx_redirect(self._order_change_url(object_id))

        issue_return_receipt.delay(order.id, by_staff=True)
        messages.success(
            request,
            _(
                "Scheduled the return receipt for order #%(order_id)s. Its "
                "myDATA status appears under Return Receipts."
            )
            % {"order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Regenerate receipt (same number)"),
        variant=ActionVariant.WARNING,
        icon="refresh",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Regenerate the receipt"),
            description=_(
                "Renders the receipt PDF again under the same number and date. Use "
                "it to fix a damaged PDF or to apply an updated seller address or "
                "VAT number."
            ),
        ),
    )
    def regenerate_invoice(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Re-render the receipt PDF + snapshots in place.

        Preserves the original ``invoice_number`` and ``issue_date`` so
        the sequential register stays gap-free (Greek tax law). Only
        the PDF, seller / buyer snapshots, and derived totals are
        refreshed — use this to fix a corrupted PDF or to apply an
        updated seller address/VAT ID without breaking audit traceability.
        An order with no receipt has nothing to regenerate: issuing one is
        "Issue receipt".
        """
        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        try:
            invoice = generate_invoice(order, force=True)
        except ReceiptNotIssuable as refusal:
            messages.warning(request, str(refusal))
            return hx_redirect(self._order_change_url(object_id))
        except Exception as exc:
            logger.exception(
                "Admin invoice regeneration failed for order %s", order.id
            )
            messages.error(
                request,
                _("Invoice regeneration failed: %(err)s") % {"err": str(exc)},
            )
            return hx_redirect(self._order_change_url(object_id))

        messages.success(
            request,
            _(
                "Invoice %(num)s refreshed for order #%(order_id)s "
                "(number preserved; PDF + snapshots regenerated)."
            )
            % {"num": invoice.invoice_number, "order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Send receipt to myDATA"),
        variant=ActionVariant.PRIMARY,
        icon="cloud_upload",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Send the receipt to myDATA"),
            description=_(
                "Submits this order's receipt to AADE now. Its status and MARK "
                "appear on the receipt once AADE answers."
            ),
        ),
    )
    def send_invoice_to_mydata_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Dispatch a manual myDATA submission for this order.

        Fire-and-forget via the Celery task so the admin response
        returns instantly. Status becomes visible on the Invoice
        admin's ``myDATA`` column within seconds.
        """
        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        invoice = order.invoice
        if invoice is None or not invoice.has_document():
            messages.warning(
                request,
                _(
                    "Order #%(order_id)s has no rendered invoice yet — "
                    "generate the invoice first, then submit to myDATA."
                )
                % {"order_id": order.id},
            )
            return hx_redirect(self._order_change_url(object_id))

        if invoice.mydata_status == MyDataStatus.CANCELED:
            messages.warning(request, canceled_reason(order))
            return hx_redirect(self._order_change_url(object_id))

        send_invoice_to_mydata.delay(order.id)
        messages.success(
            request,
            _(
                "Scheduled myDATA submission for invoice %(num)s "
                "(order #%(order_id)s). Refresh the Invoice admin to "
                "see the MARK once AADE responds."
            )
            % {"num": invoice.invoice_number, "order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))

    @action(
        description=_("Cancel receipt in myDATA (issued in error)"),
        variant=ActionVariant.DANGER,
        icon="cancel",
        permissions=["change", "issuing"],
        dialog=ActionDialog(
            title=_("Cancel the receipt in myDATA"),
            description=_(
                "Cancels this receipt at AADE. It cannot be undone. Only "
                "for a receipt issued in error and never used: a sale that "
                "did not happen is undone by a credit document instead."
            ),
            form_class=ShownReceiptForm,
        ),
    )
    def cancel_mydata_invoice_now(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Schedule a ``CancelInvoice`` call for the receipt that the dialog
        named, and for no other.

        Only for a receipt issued in error, and only once it has been
        registered. A sale that did not happen is undone by a credit
        document, never by cancelling the receipt.
        """
        try:
            order = Order.objects.get(pk=object_id)
        except Order.DoesNotExist:
            messages.error(request, _("Order not found."))
            return hx_redirect(self._order_change_url(object_id))

        invoice = order.invoice
        shown = form.cleaned_data["receipt"]
        if (why := another_receipt(invoice, shown)) is not None:
            messages.warning(request, why)
            return hx_redirect(self._order_change_url(object_id))
        if invoice is None or not invoice.mydata_mark:
            messages.warning(
                request,
                _(
                    "No myDATA MARK on file for order #%(order_id)s — "
                    "nothing to cancel."
                )
                % {"order_id": order.id},
            )
            return hx_redirect(self._order_change_url(object_id))

        if in_force := open_cancel.in_force_of(invoice):
            messages.warning(
                request, open_cancel.what_to_cancel_first(in_force)
            )
            return hx_redirect(self._order_change_url(object_id))

        cancel_mydata_invoice.delay(receipt_id=invoice.pk)
        messages.success(
            request,
            _(
                "Scheduled myDATA cancellation for MARK %(mark)s "
                "(order #%(order_id)s)."
            )
            % {"mark": invoice.mydata_mark, "order_id": order.id},
        )
        return hx_redirect(self._order_change_url(object_id))
