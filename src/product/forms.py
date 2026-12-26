from decimal import Decimal

from django import forms
from django.utils.translation import gettext_lazy as _
from parler.forms import TranslatableModelForm
from unfold.widgets import UnfoldBooleanSwitchWidget

from core.forms.numbers import TypedDecimalField
from product.models.product import NET_QUANTITY_FIELDS, Product


class ProductForm(TranslatableModelForm):
    """A product's page, saved while the shop goes on selling.

    ``admin.older_page`` compares each box with what the row holds now. The
    history's "revert" page shows an old version, whose stock is no count of
    anything: its box holds the stock of now as well.

    ``ProductSavingMixin`` locks the row before the form reads it and writes
    the stock through ``StockManager``.
    """

    judged_together = (NET_QUANTITY_FIELDS,)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk is None or "stock" not in self.fields:
            return
        stock = (
            Product._base_manager.filter(pk=self.instance.pk)
            .values_list("stock", flat=True)
            .first()
        )
        # The history of a product that is gone: reverting makes it anew.
        if stock is not None:
            self.initial["stock"] = stock


class ApplyDiscountForm(forms.Form):
    discount_percent = TypedDecimalField(
        label=_("Discount Percentage"),
        min_value=Decimal(0),
        max_value=Decimal(100),
        decimal_places=2,
        max_digits=5,
        error_messages={
            "required": _("Please enter a discount percentage."),
            "min_value": _("Discount cannot be negative."),
            "max_value": _("Discount cannot exceed 100%."),
        },
        help_text=_(
            # xgettext:no-python-format — "% d" here is a literal percent.
            "Enter a value between 0 and 100. For example, 25 for 25% discount."
        ),
    )

    apply_to_inactive = forms.BooleanField(
        label=_("Apply to inactive products"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        help_text=_("Check this to also apply discount to inactive products"),
    )
