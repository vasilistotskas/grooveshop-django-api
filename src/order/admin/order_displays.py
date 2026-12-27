"""The displays of the order admin: its columns, read-only fields and
summary cards."""

from datetime import timedelta
from decimal import Decimal

from django.contrib import admin
from django.utils import formats, timezone
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.decorators import display

from admin.displays import (
    ORDER_SOURCE_TYPE_VARIANT,
    ORDER_STATUS_VARIANT,
    PAYMENT_STATUS_VARIANT,
    SHIPMENT_STATE_VARIANT,
    change_link,
    choice_label,
    format_dt,
    header_two_line,
    label_cell,
    money,
    relative_time,
    source_badge,
)
from order.accounting.taxation import breakdown_by_rate, order_vat_lines
from order.admin.order_helpers import OrderAdminHelpers
from order.admin.variants import MYDATA_STATUS_VARIANT
from order.checkout.attribution import source_label
from order.checkout.google_ads_context import order_click_id
from order.enum.document_type import OrderDocumentTypeEnum
from order.lifecycle.follow_up import (
    follow_up_days,
    follow_up_reason,
    has_canceled_shipment,
    last_carrier_event_at,
    late_parcel,
)
from order.models.invoice import Invoice
from order.payments.payment import payment_provider_label
from shipping.enum import ParcelOutcome
from shipping.services import ShippingService
from user.models import UserAccount

#: Why an order whose parcel is late needs follow-up. What to do is in the
#: note on its history (``shipping.parcel_reports.MAY_STILL_ARRIVE_NOTES``).
LATE_PARCEL = {
    ParcelOutcome.UNCOLLECTED: _(
        "Needs follow-up: the parcel was not collected in time. The customer "
        "may still collect it for a short while."
    ),
    ParcelOutcome.LOOKED_FOR: _(
        "Needs follow-up: the carrier cannot find the parcel and is looking "
        "for it."
    ),
}


def _attribution_field(field: str, description):
    """A read-only change-form field showing one ``OrderAttribution``
    column — "-" for an order placed before attribution existed, and for
    a cart source its cart never recorded."""

    @admin.display(description=description)
    def _field(self, obj):
        attribution = getattr(obj, "attribution", None)
        if attribution is None:
            return None
        if field == "source_type":
            return attribution.get_source_type_display()
        if field == "source":
            return source_label(attribution.source, attribution.source_type)
        if field == "cart_source_type":
            return (
                attribution.get_cart_source_type_display()
                if attribution.cart_source_type
                else None
            )
        if field == "cart_source":
            return (
                source_label(
                    attribution.cart_source, attribution.cart_source_type
                )
                if attribution.cart_source_type
                else None
            )
        return getattr(attribution, field) or None

    _field.__name__ = f"attribution_{field}"
    return _field


#: The read-only fields of the ad click, on the form only when the order
#: holds one.
CLICK_ID_FIELDS = ("ad_click_id", "ad_click_id_type", "ad_click_id_saved")
CLICK_ID_LABELS = (
    _("Ad click ID"),
    _("Ad click ID type"),
    _("Ad click ID saved"),
)


class OrderDisplaysMixin(OrderAdminHelpers):
    """The columns, read-only fields and summary cards of the order
    admin."""

    @admin.display(description=_("Wholesale pricing"))
    def wholesale_pricing(self, obj):
        """Which B2B group priced this order — the ONLY visibility for
        the ``metadata["b2b_pricing"]`` audit stamp."""
        info = (obj.metadata or {}).get("b2b_pricing")
        if not info:
            return _("Retail (no group pricing)")
        return _(
            # The bare % would otherwise make xgettext flag this as a
            # python-format string and msgfmt hard-fail on the Greek
            # translation (whose % is followed by a non-directive).
            # xgettext:no-python-format
            "Group “{name}” — {percent}% off net"
        ).format(
            name=info.get("group_name", "?"),
            percent=info.get("discount_percent", "?"),
        )

    status_label = choice_label(
        "status", variants=ORDER_STATUS_VARIANT, description=_("Status")
    )
    payment_status_label = choice_label(
        "payment_status",
        variants=PAYMENT_STATUS_VARIANT,
        description=_("Payment"),
    )

    @display(
        description=_("Follow-up"),
        ordering="needs_follow_up",
        label={"follow_up": "info"},
    )
    def follow_up_flag(self, obj):
        """A blue badge beside the status when the shopper has waited."""
        if not getattr(obj, "needs_follow_up", False):
            return None
        return "follow_up", _("Follow up")

    @admin.display(description=_("Follow-up"))
    def follow_up_note(self, obj):
        """Why and since when the order needs follow-up, with the
        carrier's last word on the parcel."""
        if not obj or not getattr(obj, "needs_follow_up", False):
            return "—"
        last_event = last_carrier_event_at(obj)
        carrier = format_html(
            "{}: {}",
            _("Last carrier event"),
            format_dt(last_event) if last_event else _("none yet"),
        )
        if has_canceled_shipment(obj):
            return format_html(
                "{} {}",
                _(
                    "Needs follow-up: the parcel was canceled while the "
                    "order is still open. Create a new parcel or cancel "
                    "the order."
                ),
                carrier,
            )
        if late := late_parcel(obj):
            return format_html("{} {}", LATE_PARCEL[late], carrier)
        since = timezone.localdate(obj.created_at) + timedelta(
            days=follow_up_days()
        )
        return format_html(
            "{} {}: {}. {}",
            _("Needs follow-up since"),
            formats.date_format(since, "SHORT_DATE_FORMAT"),
            follow_up_reason(obj),
            carrier,
        )

    def _summary(self, request, order) -> list[dict]:
        shipment = self.shipment_state(order)
        invoice = Invoice.objects.filter(order=order).first()
        return [
            {
                "title": _("Status"),
                "value": label_cell(
                    order.get_status_display(),
                    ORDER_STATUS_VARIANT.get(order.status, "default"),
                ),
                "footer": relative_time(order.status_updated_at),
            },
            {
                "title": _("Payment"),
                "value": label_cell(
                    order.get_payment_status_display(),
                    PAYMENT_STATUS_VARIANT.get(order.payment_status, "default"),
                ),
                "footer": self.payment_method_label(order),
            },
            {
                "title": _("Total"),
                "value": self._total(order),
                # ``get_object`` reads ``get_queryset``, which annotates it.
                "footer": ngettext(
                    "%(count)d item", "%(count)d items", order.item_count
                )
                % {"count": order.item_count},
            },
            {
                "title": _("Customer"),
                "value": change_link(
                    self.admin_site,
                    UserAccount,
                    order.user_id,
                    order.customer_full_name,
                )
                if order.user_id
                else order.customer_full_name,
                "footer": order.email,
            },
            {
                "title": _("Shipment"),
                "value": label_cell(
                    shipment[1],
                    SHIPMENT_STATE_VARIANT.get(shipment[0], "default"),
                )
                if shipment
                else "—",
                "footer": self.shipping_info(order),
            },
            self._document_card(
                order, invoice, platform_issues=self._issues_receipts(request)
            ),
        ]

    @staticmethod
    def _document_card(order, invoice, *, platform_issues: bool) -> dict:
        """The order's tax document: the receipt the platform issues, or,
        for an invoice order, the invoice staff issue in timologio. A store
        that issues its receipts outside the platform has no receipt here,
        and the card says so rather than leaving an unexplained gap."""
        if order.document_type == OrderDocumentTypeEnum.INVOICE.value:
            number = (
                order.timologio_invoice_number or order.timologio_invoice_mark
            )
            return {
                "title": _("Invoice"),
                "value": number or "—",
                "footer": _("Issued in timologio")
                if number
                else _("To be issued in timologio"),
            }
        if invoice is not None:
            return {
                "title": _("Receipt"),
                "value": invoice.invoice_number,
                "footer": label_cell(
                    invoice.get_mydata_status_display(),
                    MYDATA_STATUS_VARIANT.get(invoice.mydata_status, "default"),
                ),
            }
        return {
            "title": _("Receipt"),
            "value": "—",
            "footer": ""
            if platform_issues
            else _("Issued by the store outside the platform"),
        }

    @admin.display(description=_("To issue in timologio"))
    def timologio_summary(self, obj):
        """What staff need to issue the invoice in timologio: the buyer's
        identity and the VAT rows of the order, the figures the platform
        itself would have used (``order.accounting.taxation``)."""
        if (
            not obj
            or not obj.pk
            or obj.document_type != OrderDocumentTypeEnum.INVOICE.value
        ):
            return "—"
        address = ", ".join(
            part
            for part in (
                f"{obj.billing_street} {obj.billing_street_number}".strip(),
                f"{obj.billing_zipcode} {obj.billing_city}".strip(),
                obj.billing_country,
            )
            if part
        )
        identity = [
            (_("Company"), obj.billing_company_name),
            (_("VAT ID"), obj.billing_vat_id),
            (_("Tax office"), obj.billing_tax_office),
            (_("Business activity"), obj.billing_activity),
            (_("Address"), address),
            (_("Email"), obj.email),
        ]
        try:
            rows = breakdown_by_rate(order_vat_lines(obj))
        except ValueError:
            rows = []
        total = sum((Decimal(r["gross"]) for r in rows), Decimal(0))
        return format_html(
            "{}{}<div><strong>{}:</strong> {}</div>",
            format_html_join(
                "",
                "<div><strong>{}:</strong> {}</div>",
                ((label, value or "—") for label, value in identity),
            ),
            format_html_join(
                "",
                "<div>{}%: {} {} + {} {} = {} {}</div>",
                (
                    (
                        Decimal(r["rate"]).normalize(),
                        _("net"),
                        r["subtotal"],
                        _("VAT"),
                        r["vat"],
                        r["gross"],
                        obj.amount_due.currency.code,
                    )
                    for r in rows
                ),
            ),
            _("Total"),
            f"{total} {obj.amount_due.currency.code}",
        )

    attribution_source_type = _attribution_field(
        "source_type", _("Source type")
    )
    attribution_source = _attribution_field("source", _("Order source"))
    attribution_cart_source_type = _attribution_field(
        "cart_source_type", _("Cart source type")
    )
    attribution_cart_source = _attribution_field(
        "cart_source", _("Cart source")
    )
    attribution_medium = _attribution_field("medium", _("Traffic medium"))
    attribution_campaign = _attribution_field("campaign", _("Campaign name"))
    attribution_referrer_host = _attribution_field(
        "referrer_host", _("Referrer host")
    )
    attribution_landing_path = _attribution_field(
        "landing_path", _("Landing page")
    )

    @admin.display(description=CLICK_ID_LABELS[0])
    def ad_click_id(self, obj):
        click = order_click_id(obj.metadata)
        return click.value if click else None

    @admin.display(description=CLICK_ID_LABELS[1])
    def ad_click_id_type(self, obj):
        click = order_click_id(obj.metadata)
        return click.kind if click else None

    @admin.display(description=CLICK_ID_LABELS[2])
    def ad_click_id_saved(self, obj):
        click = order_click_id(obj.metadata)
        return format_dt(click.saved_at) if click else None

    @display(description=_("Payment Method"), ordering="pay_way__provider_code")
    def payment_method_label(self, obj):
        """The PSP when the pay way charges through one, else the
        method the shopper picked (cash on delivery has no PSP).
        ``pay_way`` is select_related and both names are in memory, so
        the column costs no query."""
        provider_code = obj.pay_way.provider_code if obj.pay_way_id else ""
        return (
            payment_provider_label(provider_code)
            or obj.get_pay_way_key_display()
            or None
        )

    @display(
        description=_("Order source"),
        label=ORDER_SOURCE_TYPE_VARIANT,
        ordering="attribution__source",
    )
    def order_source(self, obj):
        attribution = getattr(obj, "attribution", None)
        if attribution is None:
            return None
        return source_badge(attribution.source_type, attribution.source)

    @display(
        description=_("Cart source"),
        label=ORDER_SOURCE_TYPE_VARIANT,
        ordering="attribution__cart_source",
    )
    def order_cart_source(self, obj):
        attribution = getattr(obj, "attribution", None)
        if attribution is None or not attribution.cart_source_type:
            return None
        return source_badge(
            attribution.cart_source_type, attribution.cart_source
        )

    @display(description=_("Customer"), header=True, ordering="last_name")
    def customer(self, obj):
        return header_two_line(obj.customer_full_name, obj.email)

    @staticmethod
    def _total(obj) -> str:
        try:
            # Post-discount figure — what the customer actually owes.
            return money(obj.calculate_order_total_amount().amount)
        except ValueError:
            return _(
                "items %(items)s + shipping %(shipping)s (currency mismatch)"
            ) % {
                "items": money(obj.total_price_items.amount),
                "shipping": money(obj.total_price_extra.amount),
            }

    @display(description=_("Order"), ordering="id")
    def number(self, obj):
        return f"#{obj.pk}"

    @display(description=_("Total"), header=True)
    def total(self, obj):
        items = ngettext(
            "%(count)s item, qty %(qty)s",
            "%(count)s items, qty %(qty)s",
            obj.item_count,
        ) % {"count": obj.item_count, "qty": obj.total_items_quantity or 0}
        # Kept on one line: the column is as narrow as the amount.
        return [self._total(obj), items.replace(" ", "\N{NO-BREAK SPACE}")]

    @display(description=_("Shipment"), label=SHIPMENT_STATE_VARIANT)
    def shipment_state(self, obj):
        """The state of the order's shipment, as its carrier labels it."""
        carrier = ShippingService.adapter_for_order(obj)
        if carrier is None:
            return None
        shipment = carrier.shipment_for_order(obj)
        if shipment is None:
            return None
        return carrier.shipment_state(shipment)

    @display(description=_("Shipping"), ordering="tracking_number")
    def shipping_info(self, obj):
        if obj.tracking_number:
            carrier = obj.shipping_carrier or _("Unknown carrier")
            return f"{obj.tracking_number} · {carrier} · {obj.city}"
        return f"{_('No tracking')} · {obj.city}"

    @display(description=_("Created"), ordering="created_at")
    def created(self, obj):
        return f"{format_dt(obj.created_at)} ({relative_time(obj.created_at)})"
