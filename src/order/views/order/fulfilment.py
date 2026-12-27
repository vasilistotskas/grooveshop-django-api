from __future__ import annotations

import io
import logging
from io import BytesIO

from django.db import transaction
from django.http import FileResponse
from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.response import Response

from core.api.permissions import (
    StoreStaffChangePermission,
)
from core.api.views import BaseModelViewSet
from order.accounting.invoicing import SpecimenNotAvailable, render_specimen_pdf
from order.edit_rules import ORDER_HAS_VOUCHER
from order.enum.status import (
    OrderStatus,
)
from order.exceptions import (
    InvalidStatusTransitionError,
    OrderNotDeletableError,
    RefundOutstandingError,
    TrackingRefusedError,
)
from order.lifecycle.next_steps import next_statuses
from order.lifecycle.service import OrderLifecycleService
from order.lifecycle.tracking import add_tracking_info
from order.models.order import Order
from order.serializers.invoice import InvoiceDownloadResponseSerializer
from order.throttles import (
    OrderSpecimenThrottle,
)
from shipping.api_errors import unanswered
from shipping.exceptions import (
    CarrierAPIError,
    CarrierUnavailableError,
)
from shipping.services import ShippingService
from shipping.voucher_requests import REQUEST_WILL_BE_DROPPED, drops_a_request
from tenant.membership import is_store_staff

logger = logging.getLogger(__name__)


class RefundOutstanding(APIException):
    """409: the order cannot be marked REFUNDED while money paid for it can
    still be refunded; staff refund it first."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = _("Refund this order's payment first.")
    default_code = "refund_outstanding"


class VoucherRequestWaiting(APIException):
    """409: shipping the order now would end the request for its courier
    voucher, which is still to come; staff confirm it first
    (``dropVoucherRequest``)."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = REQUEST_WILL_BE_DROPPED
    default_code = "voucher_request_waiting"


class OrderHasVoucher(APIException):
    """409: the order is not deleted while a courier has a voucher of it or
    may issue one (``order.edit_rules.deletion_refusal``)."""

    status_code = status.HTTP_409_CONFLICT
    default_code = ORDER_HAS_VOUCHER


# See OrderCreateMixin: a comment, not a docstring.
class OrderFulfilmentMixin(BaseModelViewSet):
    def perform_destroy(self, instance: Order) -> None:
        try:
            super().perform_destroy(instance)
        except OrderNotDeletableError as exc:
            raise OrderHasVoucher(exc.reason) from exc

    @action(detail=True, methods=["GET"])
    def invoice(self, request, *args, **kwargs):
        """Return receipt metadata + download URL for an order.

        404 unless the receipt is registered with AADE
        (``Invoice.is_deliverable``). Permission check is done via the
        viewset's standard ``get_object`` flow which already covers
        owner/admin and guest-via-uuid access.
        """
        order = self.get_object()
        invoice = getattr(order, "invoice", None)
        if invoice is None or not invoice.is_deliverable():
            raise NotFound(
                _("This order has no registered receipt."),
                code="receipt_missing",
            )
        serializer = InvoiceDownloadResponseSerializer(
            invoice, context={"request": request}
        )
        return Response(serializer.data)

    @action(detail=True, methods=["GET"], url_path="invoice/download")
    def invoice_download(self, request, *args, **kwargs):
        """Stream the invoice PDF through Django auth.

        Why this exists instead of redirecting to ``document_file.url``:
        - FileSystem backend: ``url()`` returns ``/media/...`` which
          isn't actually served (private files live under a separate
          ``mediafiles_private/`` root).
        - S3 backend: ``AWS_QUERYSTRING_AUTH`` is ``False`` globally
          for static / public media; ``PrivateMediaStorage`` overrides
          it locally but even then direct S3 URLs leak the bucket layout.
        - Streaming through Django keeps the download gated by the
          same ``IsOwnerOrAdmin`` check as the metadata endpoint, works
          identically on every backend, and the customer's browser
          sees a clean ``api.webside.gr`` URL in history.

        Uses ``storage.open('rb')`` rather than ``open(abs_path, 'rb')``
        so it works on S3 without downloading the file to disk first
        (django-storages' S3 file object streams chunks).
        """
        order = self.get_object()
        invoice = getattr(order, "invoice", None)
        if invoice is None or not invoice.is_deliverable():
            raise NotFound(
                _("This order has no registered receipt."),
                code="receipt_missing",
            )
        return FileResponse(
            invoice.document_file.open("rb"),
            content_type="application/pdf",
            as_attachment=True,
            filename=f"{invoice.invoice_number}.pdf",
        )

    @action(
        detail=True,
        methods=["GET"],
        url_path="specimen/download",
        throttle_classes=[OrderSpecimenThrottle],
    )
    def specimen_download(self, request, *args, **kwargs):
        """Stream a freshly rendered specimen receipt (demo stores only)."""
        order = self.get_object()
        try:
            pdf_bytes = render_specimen_pdf(order)
        except SpecimenNotAvailable as exc:
            raise NotFound(
                _("This order has no specimen receipt."),
                code="specimen_receipt_missing",
            ) from exc
        return FileResponse(
            io.BytesIO(pdf_bytes),
            content_type="application/pdf",
            as_attachment=True,
            filename=f"specimen-{order.id}.pdf",
        )

    @action(detail=True, methods=["POST"])
    def add_tracking(self, request, *args, **kwargs):
        """Add tracking information to an order."""
        order = self.get_object()

        if not is_store_staff(request.user):
            raise PermissionDenied(
                _("Only staff can add tracking information"), code="staff_only"
            )

        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        validated_data = request_serializer.validated_data
        tracking_number = validated_data["tracking_number"]
        shipping_carrier = validated_data["shipping_carrier"]

        # ``add_tracking_info`` decides from the locked row, so a carrier
        # sync that shipped the order meanwhile is no conflict; anything else
        # it raises is a real error, a 500 Django logs.
        try:
            order = add_tracking_info(
                order=order,
                tracking_number=tracking_number,
                shipping_carrier=shipping_carrier,
                auto_update_status=True,
            )
        except TrackingRefusedError as exc:
            raise ValidationError(
                {"tracking_number": [exc.refusal.message]},
                code=exc.refusal.code,
            ) from exc

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            OrderLifecycleService.get_order_by_id(order.id),
            context=self.get_serializer_context(),
        )
        return Response(response_serializer.data)

    @action(detail=True, methods=["POST"])
    def update_status(self, request, *args, **kwargs):
        """Update the status of an order."""
        order = self.get_object()

        if not is_store_staff(request.user):
            raise PermissionDenied(
                _("Only staff can update order status"), code="staff_only"
            )

        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        validated_data = request_serializer.validated_data
        status_value = validated_data["status"]

        try:
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order.pk)
                if (
                    status_value == OrderStatus.SHIPPED
                    and not validated_data["drop_voucher_request"]
                    and status_value in next_statuses(order)
                    and drops_a_request(order)
                ):
                    raise VoucherRequestWaiting()
                OrderLifecycleService.update_order_status(order, status_value)

            order = OrderLifecycleService.get_order_by_id(order.id)

            response_serializer_class = self.get_response_serializer()
            response_serializer = response_serializer_class(
                order, context=self.get_serializer_context()
            )
            return Response(response_serializer.data)

        except RefundOutstandingError as e:
            raise RefundOutstanding(
                _(
                    "Refund this order's payment first: %(amount)s paid for "
                    "it has not gone back yet, counting refunds still "
                    "waiting for an answer."
                )
                % {"amount": e.refundable}
                if e.refundable > 0
                else None
            ) from e
        except InvalidStatusTransitionError as e:
            logger.warning("Invalid status transition: %s", e)
            if e.new_status == OrderStatus.CANCELED:
                raise ValidationError(
                    {
                        "detail": _(
                            "An order is canceled through its cancel "
                            "action, which releases its stock and refunds "
                            "its payment."
                        )
                    },
                    code="cancel_through_cancel_action",
                ) from e
            raise ValidationError(
                {
                    "detail": _("Invalid status transition."),
                    "current_status": e.current_status,
                    "new_status": e.new_status,
                    "allowed_transitions": e.allowed,
                },
                code="invalid_status_transition",
            ) from e
        except ValueError as e:
            logger.error("Error updating order status: %s", e)
            raise ValidationError(
                {
                    "detail": _(
                        "An error occurred while processing your request."
                    )
                },
                code="order_update_failed",
            ) from e

    @action(
        detail=True,
        methods=["get"],
        url_path="shipment_label",
    )
    def shipment_label(self, request, pk=None):
        """Download the carrier label PDF — provider-agnostic.

        Looks up the order's ``shipping_provider`` and dispatches to
        the matching carrier adapter via the shipping registry.  Lets
        the frontend hit a single endpoint regardless of which courier
        is fulfilling the order.
        """

        order = self.get_object()

        label_bytes = ShippingService.fetch_label_bytes(
            order, by_store_staff=is_store_staff(request.user)
        )
        if label_bytes is None:
            raise NotFound(
                _("No carrier shipment found for this order."),
                code="shipment_missing",
            )

        provider_code = order.shipping_provider.code
        return FileResponse(
            BytesIO(label_bytes),
            content_type="application/pdf",
            as_attachment=True,
            filename=f"{provider_code}-{order.id}.pdf",
        )

    @action(
        detail=True,
        methods=["post"],
        url_path="shipment_cancel",
        permission_classes=[StoreStaffChangePermission],
    )
    def shipment_cancel(self, request, pk=None):
        """Cancel the carrier shipment — provider-agnostic.

        Admin-only.  Dispatches to the order's carrier adapter; the
        provider's own state-machine rules apply (BoxNow rejects
        already-shipped parcels with P420; ACS rejects vouchers
        already in a pickup list).
        """

        order = self.get_object()

        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        reason: str = request_serializer.validated_data.get("reason", "")

        adapter = ShippingService.adapter_for_order(order)
        if adapter is None:
            raise NotFound(
                _("No carrier shipment found for this order."),
                code="shipment_missing",
            )
        shipment = adapter.shipment_for_order(order)
        if shipment is None:
            raise NotFound(
                _("No carrier shipment found for this order."),
                code="shipment_missing",
            )

        try:
            adapter.cancel_shipment(shipment, reason=reason)
        except CarrierUnavailableError as exc:
            # No answer from the carrier, or the work is already running
            # here: a 503 or a 409, never a refusal (#650).
            logger.warning(
                "Shipment cancel (generic) not answered | order=%s | "
                "provider=%s | %s",
                order.id,
                order.shipping_provider.code,
                exc,
            )
            raise unanswered(exc) from exc
        except CarrierAPIError as exc:
            logger.warning(
                "Shipment cancel (generic) failed | order=%s | "
                "provider=%s | msg=%s",
                order.id,
                order.shipping_provider.code,
                exc,
            )
            # Surface the carrier's parsed business message
            # (``CarrierAPIError.text``) rather than ``str(exc)``, which
            # CodeQL treats as exception text (py/stack-trace-exposure).
            detail = exc.text or _("The carrier rejected the cancellation.")
            return Response(
                {"detail": detail, "code": "carrier_cancellation_rejected"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        order = OrderLifecycleService.get_order_by_id(order.id)
        response_serializer_class = self.get_response_serializer()
        serializer = response_serializer_class(
            order, context=self.get_serializer_context()
        )
        return Response(serializer.data)
