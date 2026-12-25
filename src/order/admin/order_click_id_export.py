"""The order admin's export of ad clicks, for a store that uploads its own
conversions."""

import csv
from datetime import datetime

from django.contrib import messages
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.decorators import action

from admin.export import over_export_limit
from admin.reports import BYTE_ORDER_MARK
from order.admin.order_displays import CLICK_ID_LABELS
from order.checkout.google_ads_context import order_click_id
from order.models.order import Order

HEADINGS = (
    _("Order Number"),
    _("Purchase time"),
    _("Amount Due"),
    _("Currency"),
    _("Status"),
    *CLICK_ID_LABELS,
)


def _time(value: datetime) -> str:
    """*value* in the store's time zone, as Google Ads reads a conversion
    time from a file: ``2026-03-04 12:15:00+0200``
    (https://support.google.com/google-ads/answer/7014069)."""
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M:%S%z")


class OrderClickIdExportMixin:
    """The order admin's list action that exports ad clicks."""

    @action(
        description=_("Export ad click IDs (CSV)"),
        permissions=["view"],
        icon="ads_click",
    )
    def export_ad_clicks(
        self, request: HttpRequest, queryset: QuerySet[Order]
    ) -> HttpResponse | None:
        """The selected orders that hold a click id and count as a purchase,
        one row each: what a conversion upload matches an order by, and
        nothing about the buyer.

        Which orders and their purchase time
        (``OrderQuerySet.with_purchase_time``), the order number, the amount
        and the currency are the ones ``google_ads_dm`` reports, so Google
        drops a purchase it already has. The click id is written as stored:
        ``CLICK_ID_PATTERN`` admits only letters, digits, ``_`` and ``-``,
        and an apostrophe before one (``admin.export.csv_cell``) would
        stop it matching.
        """
        if over_export_limit(request, queryset):
            return None
        orders = (
            Order.objects.with_purchase_time()
            .filter(pk__in=queryset.order_by().values("pk"))
            .order_by("purchase_time", "pk")
        )
        rows = []
        without_click = not_purchased = 0
        for order in orders:
            click = order_click_id(order.metadata)
            if click is None:
                without_click += 1
            elif order.purchase_time is None:
                not_purchased += 1
            else:
                rows.append(
                    (
                        order.pk,
                        _time(order.purchase_time),
                        f"{order.amount_due.amount:.2f}",
                        order.amount_due.currency.code,
                        order.get_status_display(),
                        click.value,
                        click.kind,
                        _time(click.saved_at) if click.saved_at else "",
                    )
                )
        if without_click:
            messages.warning(
                request,
                ngettext(
                    "%(count)d order was left out: it has no ad click ID.",
                    "%(count)d orders were left out: they have no ad click ID.",
                    without_click,
                )
                % {"count": without_click},
            )
        if not_purchased:
            messages.warning(
                request,
                ngettext(
                    "%(count)d order was left out: its online payment has not "
                    "been completed.",
                    "%(count)d orders were left out: their online payment has "
                    "not been completed.",
                    not_purchased,
                )
                % {"count": not_purchased},
            )
        if not rows:
            return None

        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="ad-clicks.csv"'
        response.write(BYTE_ORDER_MARK)
        writer = csv.writer(response, quoting=csv.QUOTE_ALL)
        writer.writerow(HEADINGS)
        writer.writerows(rows)
        return response
