from __future__ import annotations

import uuid
from typing import Self

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.db.models.functions import UUID4
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel


class ReminderConsentModel(TimeStampMixinModel):
    """What proves a guest's consent to the reminders (GDPR art. 7(1)), as
    ``user.UserSubscription`` keeps it for the newsletter form."""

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
    consent_ip = models.GenericIPAddressField(
        _("Consent IP"), null=True, blank=True
    )
    consent_user_agent = models.CharField(
        _("Consent User Agent"),
        max_length=512,
        blank=True,
        default="",
        db_default="",
    )
    consented_at = models.DateTimeField(
        _("Consented At"),
        null=True,
        blank=True,
        help_text=_("When the guest ticked the box."),
    )

    class Meta(TypedModelMeta):
        abstract = True


class CheckoutVisitQuerySet(models.QuerySet["CheckoutVisit"]):
    def consented(self) -> Self:
        """The visits of guests who asked to be reminded and did not take it
        back, whether or not the store may write to them."""
        return self.filter(cart__user__isnull=True, consented_at__isnull=False)

    def forget_address(self) -> int:
        """Delete the address of these guests' visits and everything kept
        with it, once no reminder will go to it. What stays, that this cart's
        guest ticked the box and when, says nothing about anybody. Its
        sequence is a new one, for the old one names the proof of the consent
        (:class:`ReminderConsent`). Returns how many held an address."""
        return self.exclude(email="").update(
            email="",
            address_hash="",
            language="",
            consent_text="",
            consent_ip=None,
            consent_user_agent="",
            sequence=UUID4(),
            last_step_hours=0,
            last_sent_at=None,
            informed_at=None,
            told_hours=[],
            updated_at=timezone.now(),
        )


class CheckoutVisitManager(
    models.Manager["CheckoutVisit", CheckoutVisitQuerySet]
):
    _queryset_class = CheckoutVisitQuerySet

    def consented(self) -> CheckoutVisitQuerySet:
        return self.get_queryset().consented()


class CheckoutVisit(ReminderConsentModel):
    """The last time a cart was at the checkout, and the reminders sent
    since: what ``cart.checkout_reminder`` decides the next reminder by.

    One row per cart. It goes when the cart becomes an order, with the cart,
    and once no reminder can follow the visit
    (``cart.tasks.purge_ended_checkout_visits``).

    A guest's cart has a row only when they ticked the checkout's marketing
    box. The address is kept for the reminders alone: it is not kept, or goes
    (``CheckoutVisitQuerySet.forget_address``), when none may follow, and with
    the last one. The row then only says that the box was ticked, which is all
    the cart ever tells. What stays after a reminder went out is
    :class:`ReminderConsent`.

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
    sequence = models.UUIDField(
        _("Sequence"),
        default=uuid.uuid4,
        help_text=_(
            "The reminders of one checkout. Each one's delivery is named "
            "after it, so an attempt made again is the same delivery."
        ),
    )
    last_step_hours = models.PositiveSmallIntegerField(
        _("Last reminder step"),
        default=0,
        help_text=_(
            "The hours of the last reminder sent in this sequence. It is "
            "written before the email is sent."
        ),
    )
    last_sent_at = models.DateTimeField(
        _("Last reminder at"), null=True, blank=True
    )

    # A guest's only: an account is written to at its own address.
    email = models.EmailField(
        _("Email"),
        blank=True,
        default="",
        db_default="",
        help_text=_("The address a guest agreed to be reminded at."),
    )
    address_hash = models.CharField(
        _("Address hash"), max_length=64, blank=True, default="", db_default=""
    )
    informed_at = models.DateTimeField(
        _("Told of the consent at"),
        null=True,
        blank=True,
        help_text=_(
            "When the email that tells the guest of this consent was sent. "
            "No reminder goes out before it."
        ),
    )
    told_hours = ArrayField(
        models.PositiveSmallIntegerField(),
        blank=True,
        default=list,
        db_default=[],
        verbose_name=_("Reminder steps told of"),
        help_text=_(
            "The store's reminder hours when that email was written: it says "
            "how many reminders can follow and until when, so the guest gets "
            "none at another step."
        ),
    )

    objects: CheckoutVisitManager = CheckoutVisitManager()

    class Meta(TypedModelMeta):
        verbose_name = _("Checkout visit")
        verbose_name_plural = _("Checkout visits")
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["checkout_at"], name="cart_checkout_at_ix"),
            BTreeIndex(fields=["address_hash"], name="cart_checkout_addr_ix"),
        ]

    def __str__(self) -> str:
        return f"{self.cart_id}: {self.checkout_at:%Y-%m-%d %H:%M}"


class ReminderConsent(ReminderConsentModel):
    """The proof that a guest agreed to a reminder that went out.

    Written with the first reminder of a sequence, never for a guest who was
    not written to. It names the address by its keyed hash only
    (``emails.optout.address_hash``) and no cart, and is also what keeps an
    address nobody confirmed to one sequence in
    ``cart.reminder_switch.GUEST_SEQUENCE_REST``, after which it is deleted.
    """

    sequence = models.UUIDField(_("Sequence"))
    address_hash = models.CharField(_("Address hash"), max_length=64)
    last_sent_at = models.DateTimeField(_("Last reminder at"))

    class Meta(TypedModelMeta):
        verbose_name = _("Checkout reminder consent")
        verbose_name_plural = _("Checkout reminder consents")
        constraints = [
            models.UniqueConstraint(
                fields=["sequence", "consented_at"],
                name="cart_reminder_consent_once",
            )
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(
                fields=["address_hash", "last_sent_at"],
                name="cart_reminder_consent_addr_ix",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.sequence}: {self.last_sent_at:%Y-%m-%d %H:%M}"
