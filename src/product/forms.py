from copy import copy
from decimal import Decimal
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from parler.forms import TranslatableModelForm
from unfold.widgets import UnfoldBooleanSwitchWidget

from core.forms.numbers import TypedDecimalField
from product.models.product import Product

STOCK_MOVED = _(
    "Nothing is saved yet. You typed a stock of %(typed)d, but it moved from "
    "%(seen)d to %(now)d while this page was open, by an order for example. "
    "The box shows the stock of now: correct it if it is not right, then save "
    "again. Everything else you typed is still here."
)

STOCK_NOT_KNOWN = _(
    "Nothing is saved yet. You typed a stock of %(typed)d and it is %(now)d "
    "now. The box shows the stock of now: correct it if it is not right, then "
    "save again. Everything else you typed is still here."
)

PHOTOS_AGAIN = _(
    "Choose your new photos again: the browser does not keep them."
)


class ProductForm(TranslatableModelForm):
    """A product's page, saved while the shop goes on selling.

    The page posts every box, the stock among them, so a stock nobody edited
    is told from an edited one by what the page showed: it is sent beside the
    box (``show_hidden_initial``). One nobody edited becomes the stock of
    now. One that staff edited while it moved is refused, and the form that
    comes back shows the stock of now, so that saving it again is a decision
    made on that number. A page that does not say what it showed is held to
    the same rule: it was opened before the release that added this.

    ``ProductSavingMixin`` locks the row before the form reads it and writes
    the stock through ``StockManager``.
    """

    #: The stock the row holds, under the save's lock. ``instance`` cannot
    #: say it: on the history's "revert" page it is an old version.
    stock_now: int | None = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk is None or "stock" not in self.fields:
            return
        self.stock_now = (
            Product._base_manager.filter(pk=self.instance.pk)
            .values_list("stock", flat=True)
            .first()
        )
        if self.stock_now is None:
            # The history of a product that is gone: reverting makes it anew.
            return
        self.initial["stock"] = self.stock_now
        self.fields["stock"].show_hidden_initial = True

    def clean_stock(self) -> int:
        typed = self.cleaned_data["stock"]
        now = self.stock_now
        if now is None or typed == now:
            return typed
        seen = self._stock_shown()
        if seen == now:
            return typed
        self._show_stock(now)
        if typed == seen:
            return now
        refusal = [
            ValidationError(
                STOCK_NOT_KNOWN if seen is None else STOCK_MOVED,
                code="stock_moved",
                params={"typed": typed, "seen": seen, "now": now},
            )
        ]
        if self.files:
            refusal.append(ValidationError(PHOTOS_AGAIN, code="stock_moved"))
        raise ValidationError(refusal)

    def _stock_shown(self) -> int | None:
        """The stock the page showed, or ``None`` when it does not say."""
        shown = self.data.get(self.add_initial_prefix("stock"))
        try:
            return self.fields["stock"].to_python(shown)
        except ValidationError:
            return None

    def _show_stock(self, stock: int) -> None:
        """What the page shows, and says it showed, if it comes back."""
        data: Any = copy(self.data)
        data[self.add_prefix("stock")] = str(stock)
        data[self.add_initial_prefix("stock")] = str(stock)
        self.data = data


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
