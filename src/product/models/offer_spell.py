"""The legal record of a lower price every shopper was offered, which the
product's page did not show as its price.

Two offers lower what one piece costs without lowering the price of the page
(``promotion.offers.load_price_promotions``): an amount given once per order,
so a second piece costs more, and a code shown to everybody, so only who
types it pays less. The lowest price of the 30 days before a reduction counts
both (Directive 98/6/EC, art. 6a; Commission notice 2021/C 526/02, 2.3).

A row is one period during which that price was constant and below the page's,
and the product on sale. No row for a time means that nobody was offered less
than ``ProductPriceSpell`` says. Append-only like it: the only mutation is
closing the current row, and nothing deletes one. ``product.pricing.service``
writes both, in one transaction.
"""

from __future__ import annotations

from django.conf import settings
from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.db.models import CheckConstraint, Q, UniqueConstraint
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from djmoney.models.fields import MoneyField


class ProductOfferSpell(models.Model):
    id = models.BigAutoField(primary_key=True)
    product = models.ForeignKey(
        "product.Product",
        on_delete=models.CASCADE,
        related_name="offer_spells",
        verbose_name=_("Product"),
    )
    price = MoneyField(
        _("Price with the offer"),
        max_digits=11,
        decimal_places=2,
        default_currency=settings.DEFAULT_CURRENCY,
        currency_choices=[
            (settings.DEFAULT_CURRENCY, settings.DEFAULT_CURRENCY)
        ],
        help_text=_(
            "What one piece cost with VAT in a cart of its own, with an "
            "amount off or a code that every customer could use."
        ),
    )
    valid_from = models.DateTimeField(_("Valid from"))
    valid_to = models.DateTimeField(
        _("Valid to"),
        null=True,
        blank=True,
        help_text=_("Empty while the offer runs."),
    )
    began_after = models.DateTimeField(
        _("Began after"),
        null=True,
        blank=True,
        help_text=_(
            "The last moment it is known that nobody was offered this price. "
            "Empty when nothing says: no earlier price stands beside it then."
        ),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Lower price with an offer")
        verbose_name_plural = _("Lower prices with an offer")
        ordering = ["product_id", "valid_from"]
        indexes = [
            BTreeIndex(
                fields=["product", "valid_from"], name="offerspell_prod_from_ix"
            ),
        ]
        constraints = [
            UniqueConstraint(
                fields=["product"],
                condition=Q(valid_to__isnull=True),
                name="offerspell_one_current_per_product",
            ),
            CheckConstraint(
                condition=Q(valid_to__isnull=True)
                | Q(valid_to__gte=models.F("valid_from")),
                name="offerspell_valid_range",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.product_id} {self.price} from {self.valid_from:%Y-%m-%d %H:%M}"
