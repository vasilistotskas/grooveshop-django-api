"""Product back-in-stock and price-drop subscription alerts.

Complements the existing favourite-based price-drop notifications: a user
(or guest via email) can subscribe to a specific product and be notified
when it comes back in stock, or when its price drops below a chosen
target. Unlike favourites, subscriptions are single-shot — once an alert
fires, `notified_at` is set and the subscription deactivates so we never
spam.
"""

from __future__ import annotations

from django.contrib.postgres.indexes import BTreeIndex
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from djmoney.models.fields import MoneyField

from core.models import TimeStampMixinModel, UUIDModel
from core.utils.email import normalise_address
from core.utils.i18n import get_user_language, store_language


class ProductAlertKind(models.TextChoices):
    RESTOCK = "restock", _("Restock")
    PRICE_DROP = "price_drop", _("Price drop")


class ProductAlert(TimeStampMixinModel, UUIDModel):
    """A user- or email-bound, single-shot product alert subscription."""

    id = models.BigAutoField(primary_key=True)
    kind = models.CharField(
        _("Kind"),
        max_length=16,
        choices=ProductAlertKind.choices,
    )
    product = models.ForeignKey(
        "product.Product",
        on_delete=models.CASCADE,
        related_name="alerts",
        verbose_name=_("Product"),
    )
    user = models.ForeignKey(
        "user.UserAccount",
        on_delete=models.CASCADE,
        related_name="product_alerts",
        null=True,
        blank=True,
        verbose_name=_("User"),
    )
    email = models.EmailField(_("Email"), blank=True, default="")
    target_price = MoneyField(
        _("Target price"),
        max_digits=11,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=_(
            "For price_drop alerts: trigger when the product's price "
            "falls to or below this value. Ignored for restock alerts."
        ),
    )
    language_code = models.CharField(
        _("Language"),
        max_length=10,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The language the visitor subscribed in, which their alert "
            "email is written in. Empty means the store's language."
        ),
    )
    is_active = models.BooleanField(_("Is active"), default=True)
    notified_at = models.DateTimeField(_("Notified at"), null=True, blank=True)
    # A guest's alert waits, inactive, for the click on the link emailed
    # to its address (double opt-in): ``confirmation_sent_at`` is when it
    # was last asked for, ``confirmed_at`` when the link was used. A
    # signed-in customer's alert is active at once and has neither.
    confirmation_sent_at = models.DateTimeField(
        _("Confirmation sent at"), null=True, blank=True
    )
    confirmed_at = models.DateTimeField(
        _("Confirmed at"), null=True, blank=True
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Product alert")
        verbose_name_plural = _("Product alerts")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["kind", "product", "user"],
                condition=models.Q(user__isnull=False),
                name="unique_product_alert_user",
            ),
            models.UniqueConstraint(
                fields=["kind", "product", "email"],
                condition=models.Q(user__isnull=True) & ~models.Q(email=""),
                name="unique_product_alert_email",
            ),
            models.CheckConstraint(
                condition=models.Q(user__isnull=False) | ~models.Q(email=""),
                name="product_alert_has_recipient",
            ),
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(
                fields=["product", "kind", "is_active"],
                name="product_alert_active_ix",
            ),
        ]

    def __str__(self) -> str:
        recipient = (
            self.user.email
            if self.user_id
            else self.email or gettext("Anonymous")
        )
        return gettext("%(kind)s — %(recipient)s — product %(product)s") % {
            "kind": self.get_kind_display(),
            "recipient": recipient,
            "product": self.product_id,
        }

    @property
    def awaiting_confirmation(self) -> bool:
        """A guest alert whose emailed link has not been used yet."""
        return (
            not self.is_active
            and self.confirmation_sent_at is not None
            and self.confirmed_at is None
        )

    @property
    def is_live(self) -> bool:
        """Armed: its email goes out when the product fires."""
        return self.is_active and self.notified_at is None

    @property
    def email_language(self) -> str:
        """The language this alert's email is written in.

        A member's own preference; a guest's is the language they
        subscribed in, else the store's.
        """
        if self.user_id:
            return get_user_language(self.user)
        return self.language_code or store_language()

    def clean(self) -> None:
        super().clean()
        # The form the row is saved in, before anything asks the database
        # whether the address is taken.
        self.email = normalise_address(self.email)
        if not self.user_id and not self.email:
            raise ValidationError(
                _("Either a user or an email must be provided.")
            )
        if self.kind == ProductAlertKind.PRICE_DROP and not self.target_price:
            raise ValidationError(
                {
                    "target_price": _(
                        "target_price is required for price-drop alerts."
                    )
                }
            )
