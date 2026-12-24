from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.fields.url import WebURLField
from core.models import TimeStampMixinModel
from core.validators.url import WebURLValidator

ADDRESS_MAX_LENGTH = 500

MANUFACTURER_FIELDS = ("name", "postal_address", "email", "website")
RESPONSIBLE_FIELDS = (
    "responsible_name",
    "responsible_postal_address",
    "responsible_email",
    "responsible_website",
)

_WEB_ADDRESS = WebURLValidator(schemes=["http", "https"])


def _empty(fields: tuple[str, ...]) -> Q:
    return Q(**dict.fromkeys(fields, ""))


def _complete(fields: tuple[str, ...]) -> Q:
    """A name, a postal address and at least one electronic address, each
    with something other than white space in it."""
    name, postal_address, email, website = (
        Q(**{f"{field}__regex": r"\S"}) for field in fields
    )
    return name & postal_address & (email | website)


class Manufacturer(TimeStampMixinModel):
    """Who makes a product, as the product page has to name them.

    Regulation (EU) 2023/988 (general product safety), art. 19: an offer
    made at a distance shows the manufacturer's name, postal and electronic
    address (a) and, where the manufacturer is not established in the
    Union, the same of the responsible person of art. 16(1) of that
    Regulation or art. 4(1) of Regulation (EU) 2019/1020 (b). It does not
    cover every product (art. 2(2) leaves out food, medicines, living plants
    and animals, antiques and others), so having none is allowed. A brand
    points to one and a product may name another
    (``Product.effective_manufacturer``).

    A store that markets goods under its own name is their manufacturer
    (art. 3(8)). That row (``is_store``) holds no details: they are the
    store's legal identity, read when they are shown (``product.safety``),
    so the two can never disagree. It has no responsible person, because every
    store on the platform is established in the Union.

    Not translatable: names and addresses are written one way. The name is
    not unique, because one manufacturer outside the Union can have a
    different responsible person for different goods.
    """

    id = models.BigAutoField(primary_key=True)
    is_store = models.BooleanField(
        _("This store is the manufacturer"),
        default=False,
        db_default=False,
        help_text=_(
            "Tick it for goods sold under your store's own name, also when "
            "another company makes them for you. Your business details from "
            "the store settings are shown, so leave the fields below empty."
        ),
    )
    name = models.CharField(
        _("Name"),
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text=_("The manufacturer's name, trade name or trade mark."),
    )
    postal_address = models.TextField(
        _("Postal address"),
        max_length=ADDRESS_MAX_LENGTH,
        blank=True,
        default="",
        db_default="",
        help_text=_("Street and number, postcode, city and country."),
    )
    email = models.EmailField(_("Email"), blank=True, default="", db_default="")
    website = WebURLField(
        _("Web address"),
        blank=True,
        default="",
        db_default="",
        validators=[_WEB_ADDRESS],
        help_text=_("Fill in the email, the web address or both."),
    )
    established_in_eu = models.BooleanField(
        _("The manufacturer is established in the European Union"),
        default=False,
        db_default=False,
        help_text=_(
            "If it is not, the law also asks for the responsible person in "
            "the European Union: fill in their details below."
        ),
    )
    responsible_name = models.CharField(
        _("Name of the responsible person"),
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The company in the European Union that answers for the "
            "product: usually the importer or the manufacturer's "
            "representative. It is printed on the product or its packaging."
        ),
    )
    responsible_postal_address = models.TextField(
        _("Postal address of the responsible person"),
        max_length=ADDRESS_MAX_LENGTH,
        blank=True,
        default="",
        db_default="",
        help_text=_("Street and number, postcode, city and country."),
    )
    responsible_email = models.EmailField(
        _("Email of the responsible person"),
        blank=True,
        default="",
        db_default="",
    )
    responsible_website = WebURLField(
        _("Web address of the responsible person"),
        blank=True,
        default="",
        db_default="",
        validators=[_WEB_ADDRESS],
        help_text=_("Fill in the email, the web address or both."),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Manufacturer")
        verbose_name_plural = _("Manufacturers")
        ordering = ["name", "id"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
        ]
        constraints = [
            # ``clean_fields`` says each of these in words, field by field.
            models.CheckConstraint(
                condition=(Q(is_store=True) & _empty(MANUFACTURER_FIELDS))
                | (Q(is_store=False) & _complete(MANUFACTURER_FIELDS)),
                name="manufacturer_details_or_store",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(is_store=True) | Q(established_in_eu=True))
                    & _empty(RESPONSIBLE_FIELDS)
                )
                | (
                    Q(is_store=False, established_in_eu=False)
                    & _complete(RESPONSIBLE_FIELDS)
                ),
                name="manufacturer_responsible_person",
            ),
            models.UniqueConstraint(
                fields=["is_store"],
                condition=Q(is_store=True),
                name="manufacturer_one_store_row",
                violation_error_message=_(
                    "There is already a manufacturer entry for this store. "
                    "Use that one."
                ),
            ),
        ]

    def __str__(self):
        if self.is_store:
            return gettext("This store")
        if self.responsible_name:
            return f"{self.name} ({self.responsible_name})"
        return self.name

    def __repr__(self):
        return f"<Manufacturer: {self.name or 'store'} ({self.pk})>"

    def clean_fields(self, exclude=None):
        """Each field's own check, then what the row as a whole must hold.

        Here and not in ``clean``, which is not told what to leave out: a
        form names in ``exclude`` the fields it has refused, whose value
        never reaches the instance, so an email typed wrongly would also be
        reported as missing.
        """
        errors: dict[str, list[ValidationError]] = {}
        try:
            super().clean_fields(exclude=exclude)
        except ValidationError as error:
            errors = error.update_error_dict(errors)
        refused = {*(exclude or ()), *errors}
        for field, error in self._detail_errors(refused).items():
            errors[field] = [error]
        if errors:
            raise ValidationError(errors)

    def _detail_errors(self, refused: set[str]) -> dict[str, ValidationError]:
        if self.is_store:
            found = self._filled_errors(
                (*MANUFACTURER_FIELDS, *RESPONSIBLE_FIELDS),
                _("Leave this empty: this store's business details are shown."),
            )
        elif self.established_in_eu:
            found = self._missing_errors(
                MANUFACTURER_FIELDS, refused
            ) | self._filled_errors(
                RESPONSIBLE_FIELDS,
                _(
                    "Leave this empty: a manufacturer established in "
                    "the European Union needs no responsible person."
                ),
            )
        else:
            found = self._missing_errors(
                MANUFACTURER_FIELDS, refused
            ) | self._missing_errors(RESPONSIBLE_FIELDS, refused)
        return {
            field: error
            for field, error in found.items()
            if field not in refused
        }

    def _filled_errors(self, fields, message) -> dict[str, ValidationError]:
        return {
            field: ValidationError(message, code="must_be_empty")
            for field in fields
            if getattr(self, field)
        }

    def _missing_errors(self, fields, refused) -> dict[str, ValidationError]:
        name, postal_address, email, website = fields
        errors = {
            field: ValidationError(
                _("This field is required."), code="required"
            )
            for field in (name, postal_address)
            if not getattr(self, field).strip()
        }
        # A refused web address is one already typed: only its own error.
        if refused.isdisjoint((email, website)) and not (
            getattr(self, email) or getattr(self, website)
        ):
            # Its own code: a form field replaces the text of a ``required``
            # error with its own.
            errors[email] = ValidationError(
                _("Fill in an email or a web address."),
                code="electronic_address_required",
            )
        return errors
