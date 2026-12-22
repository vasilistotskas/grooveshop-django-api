from __future__ import annotations

from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel


class CheckoutVisit(TimeStampMixinModel):
    """The last time a cart was at the checkout, and the reminders sent
    since: what ``cart.checkout_reminder`` decides the next reminder by.

    One row per cart. It goes when the cart becomes an order, with the cart,
    and once no reminder can follow the visit
    (``cart.tasks.purge_ended_checkout_visits``).

    A guest's cart has a row only when they ticked the checkout's marketing
    box: the address they typed, the sentence they agreed to and when
    (GDPR art. 7(1)). Nothing about a guest who did not is kept, and the row
    goes with the last reminder too.

    The database holds no constraint from a visit to its cart
    (``db_constraint=False``). The release from before this table deletes a
    cart as it creates its order, knowing nothing of the visit, and a
    constraint would refuse that order for as long as both releases serve.
    ``DB_CASCADE`` is not available (``fields.E323``: a cart reaches its
    account with a Python-level cascade). A visit left without its cart is
    never read and goes with the purge.
    """

    cart = models.OneToOneField(
        "cart.Cart",
        on_delete=models.CASCADE,
        primary_key=True,
        db_constraint=False,
        related_name="checkout_visit",
        verbose_name=_("Cart"),
    )
    checkout_at = models.DateTimeField(
        _("Last at the checkout"),
        help_text=_("Each reminder waits its hours from this moment."),
    )
    steps_sent = models.PositiveSmallIntegerField(
        _("Reminders sent"),
        default=0,
        help_text=_(
            "How many of the store's reminder steps are spent for this "
            "checkout. A step is spent before its email is sent."
        ),
    )
    last_sent_at = models.DateTimeField(
        _("Last reminder at"), null=True, blank=True
    )

    email = models.EmailField(
        _("Email"),
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The address a guest agreed to be reminded at. Empty for an "
            "account, which is written to at its own."
        ),
    )
    language = models.CharField(
        _("Language"),
        max_length=10,
        blank=True,
        default="",
        db_default="",
        help_text=_("The language the guest agreed in; the email uses it."),
    )
    consent_text = models.TextField(
        _("Consent Text"),
        blank=True,
        default="",
        db_default="",
        help_text=_("The exact consent sentence shown to the guest."),
    )
    consented_at = models.DateTimeField(
        _("Consented At"),
        null=True,
        blank=True,
        help_text=_("When the guest ticked the box."),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Checkout visit")
        verbose_name_plural = _("Checkout visits")
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["checkout_at"], name="cart_checkout_at_ix"),
        ]

    def __str__(self) -> str:
        return f"{self.cart_id}: {self.checkout_at:%Y-%m-%d %H:%M}"
