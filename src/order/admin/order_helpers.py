"""The helpers the order admin mixins share."""

from django import urls
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.http import HttpRequest
from django.shortcuts import redirect
from django.utils.translation import ngettext

from order.accounting.mydata import config as mydata_config
from order.enum.status import RETURN_HANDLING_STATUSES
from order.models.item import RESTOCK_REASON_MAX_LENGTH, OrderItem
from order.models.order import Order


class OrderAdminHelpers:
    """What several of the order admin's mixins call: where an action
    sends staff back to, the restock path and the receipt gate."""

    def _restock(
        self,
        request: HttpRequest,
        order_id: int,
        quantities: dict[int, int],
        reason: str,
    ) -> None:
        """Put returned units back in stock under the order lock, and say
        so. One path for the return dialog and the restock-only action: a
        failure (a status that takes no returns, units already put back)
        leaves nothing restocked and is shown to staff."""
        try:
            with transaction.atomic():
                # The order lock serialises this with a cancel and with a
                # second restock; ``OrderItem.refund`` judges the status
                # under it, so the API and this action share one rule.
                order = Order.objects.select_for_update().get(pk=order_id)
                for item in OrderItem.objects.filter(
                    order=order, pk__in=quantities
                ).order_by("pk"):
                    item.refund(
                        quantities[item.pk],
                        performed_by=request.user,
                        reason=reason[:RESTOCK_REASON_MAX_LENGTH],
                    )
                total = sum(quantities.values())
                self.log_change(
                    request,
                    order,
                    f"Restocked {total} returned unit(s): {reason}",
                )
        except ValidationError as exc:
            # Atomic: nothing was put back, so the dialog can be retried.
            self.message_user(request, " ".join(exc.messages), messages.ERROR)
        else:
            self.message_user(
                request,
                ngettext(
                    "Order %(order_id)s: %(count)s unit put back in stock.",
                    "Order %(order_id)s: %(count)s units put back in stock.",
                    total,
                )
                % {"order_id": order.id, "count": total},
                messages.SUCCESS,
            )

    def has_restock_permission(self, request, object_id=None):
        """Only where goods can come back: a delivered, completed or
        returned order with units not put back yet, for a user who may
        change order lines. The permission is checked here, not named in
        ``permissions=``: Unfold's system check looks a dotted permission up
        in the database, and checks must not touch it."""
        return (
            object_id is not None
            and request.user.has_perm("order.change_orderitem")
            and OrderItem.objects.filter(
                order_id=object_id,
                order__status__in=RETURN_HANDLING_STATUSES,
                refunded_quantity__lt=F("quantity"),
            ).exists()
        )

    @staticmethod
    def _issues_receipts(request) -> bool:
        """Whether the platform issues this store's retail receipts
        (``MyDataConfig.is_ready``), read once per request: Unfold asks the
        permission once per action, and the order page also needs it for
        its Receipt card."""

        issues = getattr(request, "_platform_issues_receipts", None)
        if issues is None:
            issues = mydata_config.load_config().is_ready()
            request._platform_issues_receipts = issues
        return issues

    @staticmethod
    def _order_change_url(object_id) -> str:
        return urls.reverse("admin:order_order_change", args=[object_id])

    def _redirect_to_order_change(self, object_id):
        return redirect(self._order_change_url(object_id))
