"""What the customer pays, beside the price without VAT.

The figure is ``product.pricing.service.price_paid``, worked out by the server
for what the form holds now: the page asks for it as it opens and each time
the price, the VAT, the discount, the category or the net quantity changes. The page itself does
no arithmetic.
"""

from __future__ import annotations

from copy import copy
from typing import Any

from django import forms, urls
from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponse
from django.template.loader import render_to_string
from django.utils.translation import gettext_lazy as _

from admin.displays import money
from product.models.product import (
    NET_QUANTITY_FIELDS,
    Product,
    net_quantity_problem,
)
from product.pricing.service import price_paid
from tenant import features

#: The boxes the customer's price follows from. A promotion can cover the
#: category, and the net quantity gives the price per unit.
PRICED_BY = (
    "price",
    "vat",
    "discount_percent",
    "category",
    *NET_QUANTITY_FIELDS,
)


class CustomerPriceMixin(admin.ModelAdmin):
    @admin.display(description=_("The customer pays"))
    def customer_price(self, obj: Product) -> str:
        """The price of the saved product; the page then follows the form."""
        saved = obj.pk is not None
        return render_to_string(
            "admin/product/customer_price.html",
            {
                "url": urls.reverse(
                    f"{self.admin_site.name}:product_product_customer_price"
                ),
                "product_id": obj.pk,
                "figures": customer_figures(obj) if saved else None,
            },
        )

    def customer_price_view(self, request: HttpRequest) -> HttpResponse:
        """The customer's price for the values in the query, which are read
        as the product's own form reads them."""
        product_id = request.GET.get("product", "")
        product = (
            self.get_object(request, unquote(product_id))
            if product_id
            else None
        )
        allowed = (
            self.has_change_permission(request, product)
            if product is not None
            else self.has_add_permission(request)
        )
        if not allowed:
            raise PermissionDenied
        priced = self._priced(request, product)
        filled_in = all(
            request.GET.get(name, "").strip() for name in ("price_0", "vat")
        )
        return HttpResponse(
            render_to_string(
                "admin/product/customer_price_figures.html",
                {
                    "figures": priced and customer_figures(priced),
                    "refused": filled_in and priced is None,
                },
            )
        )

    def _priced(
        self, request: HttpRequest, product: Product | None
    ) -> Product | None:
        """The product with the values of the boxes, unsaved; ``None`` for
        values that a save refuses. A quantity still without its unit, or a
        unit without its quantity, leaves the price what it is."""
        form = self._priced_form(request, product)
        if not form.is_valid():
            return None
        product = product or Product()
        for name, value in form.cleaned_data.items():
            setattr(product, name, value)
        try:
            product.clean()
        except ValidationError as error:
            if not set(error.message_dict).issubset(NET_QUANTITY_FIELDS):
                return None
        return product

    def _priced_form(
        self, request: HttpRequest, product: Product | None
    ) -> forms.Form:
        own = self.get_form(
            request, product, change=product is not None
        ).base_fields
        # What the page showed as it opened is never unclear: 1.488.
        form = forms.Form(
            request.GET,
            initial={"net_quantity": product.net_quantity}
            if product is not None
            else None,
        )
        form.fields = {name: copy(own[name]) for name in PRICED_BY}
        return form

    def get_urls(self):
        return [
            urls.path(
                "customer-price/",
                self.admin_site.admin_view(self.customer_price_view),
                name="product_product_customer_price",
            ),
            *super().get_urls(),
        ]


def customer_figures(product: Product) -> dict[str, Any]:
    """What the page says of *product*, saved or not."""
    paid = price_paid(product)
    per_unit = product.price_per_unit_at(paid)
    return {
        "paid": money(paid),
        "per_unit": per_unit and per_unit.said(money(per_unit.amount)),
        "per_unit_waits": net_quantity_problem(
            product.net_quantity, product.net_quantity_unit
        )
        is not None,
        "vat": product.vat.value,
        "discount": product.discount_percent,
        # What is off after the product's own discount is a promotion's.
        "promoted": paid != product.final_price.amount,
        "wholesale": features.feature_on("wholesale"),
    }
