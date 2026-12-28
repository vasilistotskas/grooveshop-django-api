"""The helpers the order admin mixins share."""

from django import urls
from django.contrib import admin
from django.shortcuts import redirect, render

from order.accounting.mydata import config as mydata_config
from order.admin import return_refund


class OrderAdminHelpers(admin.ModelAdmin):
    """What several of the order admin's mixins call: where an action
    sends staff back to, the restock permission and the receipt gate."""

    def has_restock_permission(self, request, object_id=None):
        """Only where goods can come back (``return_refund.restock_open``)."""
        return return_refund.restock_open(request, object_id)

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

    def _say_why_not(self, request, why, object_id):
        """What opens in place of a dialog that does not fit the order: *why*,
        and nothing to press."""
        return render(
            request,
            "admin/order/step_does_not_fit.html",
            {"why": why, "order_url": self._order_change_url(object_id)},
        )

    @staticmethod
    def _order_change_url(object_id) -> str:
        return urls.reverse("admin:order_order_change", args=[object_id])

    def _redirect_to_order_change(self, object_id):
        return redirect(self._order_change_url(object_id))
