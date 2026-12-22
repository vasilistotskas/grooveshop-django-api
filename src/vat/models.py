from decimal import Decimal

from django.contrib.postgres.indexes import BTreeIndex
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import CheckConstraint, Q, UniqueConstraint
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel, UUIDModel
from vat.constants import MYDATA_SUPPORTED_VAT_RATES
from vat.managers import VatManager

MIN_VAT_VALUE = Decimal("0.0")
MAX_VAT_VALUE = Decimal("100.0")


def validate_mydata_vat_rate(value) -> None:
    """Reject a VAT rate ``src/order/accounting/mydata/builder.py`` cannot map.

    A rate outside ``MYDATA_SUPPORTED_VAT_RATES`` would build an
    invoice fine and then raise ``ValueError`` deep inside
    ``order.accounting.mydata.service.submit_document`` for every order that uses
    it — surfacing here instead, at row-save time, is far cheaper to
    fix than a submission failure discovered after the fact.
    """
    if Decimal(value) not in MYDATA_SUPPORTED_VAT_RATES:
        allowed = ", ".join(
            f"{rate:g}%"
            for rate in sorted(MYDATA_SUPPORTED_VAT_RATES, reverse=True)
        )
        raise ValidationError(
            _(
                "%(value)s%% is not a myDATA-recognised VAT rate. "
                "Allowed rates: %(allowed)s."
            ),
            params={"value": value, "allowed": allowed},
        )


class Vat(TimeStampMixinModel, UUIDModel):
    id = models.BigAutoField(primary_key=True)
    value = models.DecimalField(
        _("Value"),
        max_digits=11,
        decimal_places=1,
        default=MIN_VAT_VALUE,
        validators=[
            MinValueValidator(
                MIN_VAT_VALUE,
                message=_("VAT value must be at least %(limit_value)s."),
            ),
            MaxValueValidator(
                MAX_VAT_VALUE,
                message=_("VAT value cannot exceed %(limit_value)s."),
            ),
            validate_mydata_vat_rate,
        ],
    )

    objects: VatManager = VatManager()

    class Meta(TypedModelMeta):
        verbose_name = _("Vat")
        verbose_name_plural = _("Vats")
        ordering = ["-created_at"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["value"], name="vat_value_ix"),
        ]
        constraints = [
            CheckConstraint(
                condition=Q(value__gte=MIN_VAT_VALUE)
                & Q(value__lte=MAX_VAT_VALUE),
                name="vat_value_range",
            ),
            # One row per rate: "the standard row" is named by its value
            # (``vat.constants.STANDARD_VAT_RATE``), so a repeated rate makes
            # that lookup a guess. ``value`` is never NULL; the condition is
            # what lets ``vat`` 0010 build this as a unique INDEX through
            # ``AddUniqueConstraintAdaptively`` (it refuses duplicates with a
            # message naming them, instead of failing half way).
            UniqueConstraint(
                fields=["value"],
                condition=Q(value__isnull=False),
                name="vat_value_unique",
                violation_error_message=_(
                    "A VAT rate with this value already exists."
                ),
            ),
        ]

    def __str__(self):
        return gettext("%(value)s%% VAT") % {"value": self.value}

    @property
    def display_name(self) -> str:
        return f"{self.value}%"
