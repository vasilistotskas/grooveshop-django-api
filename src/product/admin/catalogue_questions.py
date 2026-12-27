"""What another shop system's file does not say, asked on the import's page.
Nothing is chosen beforehand: a wrong VAT rate or language would be on every
product."""

from __future__ import annotations

from typing import Any

from django import forms
from django.conf import settings
from django.utils.formats import number_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldBooleanSwitchWidget

from core.utils.i18n import store_language
from product.catalogue.adapted import UNTAXED
from product.catalogue.shopify.gathered import TAXED
from product.catalogue.woocommerce.gathered import CLASS
from product.enum.catalogue import CatalogueSource
from product.models.catalogue_import import CatalogueImport
from vat.models import Vat

_CHOOSE = ("", _("Choose"))
#: The answers to which attribute is the brand: none, or one by its name.
_NO_BRAND, _NAMED = "none", "attribute:"

_PRICES_HELP = {
    CatalogueSource.WOOCOMMERCE: _(
        "In WooCommerce: Settings, Tax, Prices entered with tax."
    ),
    CatalogueSource.SHOPIFY: _(
        "In Shopify: Settings, Taxes and duties, Include sales tax in product "
        "price and shipping rate."
    ),
}


def _of_tax(tax: str) -> str:
    if tax == TAXED:
        return gettext("VAT of the taxed products")
    if tax == UNTAXED:
        return gettext("VAT of the products without tax")
    if tax == CLASS:
        return gettext("VAT of the standard tax class")
    if tax.startswith(CLASS):
        return gettext('VAT of the tax class "%(name)s"') % {
            "name": tax.removeprefix(CLASS)
        }
    return gettext("VAT of the products whose tax the file does not say")


class CatalogueQuestionsForm(forms.Form):
    prices_with_vat = forms.ChoiceField(
        label=_("The prices in the file"),
        choices=[_CHOOSE, ("1", _("With VAT")), ("0", _("Without VAT"))],
        widget=UnfoldAdminSelectWidget,
    )
    language = forms.ChoiceField(
        label=_("The language of the texts"),
        widget=UnfoldAdminSelectWidget,
    )
    brand_attribute = forms.ChoiceField(
        label=_("The attribute that is the brand"),
        widget=UnfoldAdminSelectWidget,
        help_text=_("The file has no brands of its own."),
    )
    create_structure = forms.BooleanField(
        label=_("Create new categories and attributes"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        help_text=_(
            "Otherwise a row that names one your store does not have is an "
            "error."
        ),
    )

    def __init__(self, this: CatalogueImport, data: Any = None) -> None:
        # As it was chosen at the upload, where the file was not read yet.
        super().__init__(
            data, initial={"create_structure": this.create_structure}
        )
        assert this.questions is not None
        if help_text := _PRICES_HELP.get(CatalogueSource(this.source)):
            self.fields["prices_with_vat"].help_text = help_text
        languages = dict(settings.LANGUAGES)
        self._set_choices(
            "language",
            [
                _CHOOSE,
                *((code, gettext(name)) for code, name in languages.items()),
            ],
        )
        self.fields["language"].help_text = gettext(
            "A new product needs a name in %(language)s."
        ) % {"language": gettext(languages[store_language()])}
        attributes = this.questions["attributes"]
        if attributes:
            self._set_choices(
                "brand_attribute",
                [
                    _CHOOSE,
                    (_NO_BRAND, _("None")),
                    *((f"{_NAMED}{name}", name) for name in attributes),
                ],
            )
        else:
            del self.fields["brand_attribute"]
        rates = [
            (str(rate), f"{number_format(rate.normalize() + 0)}%")
            for rate in Vat.objects.order_by("-value")
            .values_list("value", flat=True)
            .distinct()
        ]
        #: Each field of a rate to the tax it is of.
        self._taxes: dict[str, str] = {}
        for place, (tax, count) in enumerate(this.questions["taxes"]):
            name = f"vat_{place}"
            self._taxes[name] = tax
            self.fields[name] = forms.ChoiceField(
                label=_of_tax(tax),
                choices=[_CHOOSE, *rates],
                widget=UnfoldAdminSelectWidget,
                help_text=gettext("Products: %(count)d.") % {"count": count}
                if rates
                else gettext(
                    "Your store has no VAT rates. Add them first, then come "
                    "back to this page."
                ),
            )
        self.order_fields(["prices_with_vat", *self._taxes, "language"])

    def _set_choices(self, name: str, choices: list[tuple[str, Any]]) -> None:
        field = self.fields[name]
        assert isinstance(field, forms.ChoiceField)
        field.choices = choices

    def answers(self) -> dict[str, Any]:
        """As ``adapted.Answers`` takes them."""
        given = self.cleaned_data
        return {
            "prices_with_vat": given["prices_with_vat"] == "1",
            "vat": {tax: given[name] for name, tax in self._taxes.items()},
            "language": given["language"],
            "brand_attribute": given.get("brand_attribute", _NO_BRAND)
            .removeprefix(_NO_BRAND)
            .removeprefix(_NAMED),
        }
