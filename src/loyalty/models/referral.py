"""Who invited whom, and what the invitation paid (``loyalty.referrals``).

Three tables: the code of an account, the referral a signup recorded, and
the one decision its first completed order led to, which a full refund adds
what it took back to.
"""

from __future__ import annotations

from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel, UUIDModel
from loyalty.enum import ReferralRefusal


class ReferralCode(TimeStampMixinModel, UUIDModel):
    """An account's own code, made the first time it is asked for."""

    id = models.BigAutoField(primary_key=True)
    user = models.OneToOneField(
        "user.UserAccount",
        related_name="referral_code",
        on_delete=models.CASCADE,
        verbose_name=_("User"),
    )
    code = models.CharField(_("Code"), max_length=20, unique=True)

    class Meta(TypedModelMeta):
        verbose_name = _("Referral Code")
        verbose_name_plural = _("Referral Codes")
        ordering = ["-created_at"]
        db_table = "loyalty_referral_code"
        indexes = [*TimeStampMixinModel.Meta.indexes]

    def __str__(self):
        return self.code


class Referral(TimeStampMixinModel, UUIDModel):
    """A signup made with someone's code; ``created_at`` is the signup.

    Never changed afterwards. Either side deleting their account empties
    its own column and nothing else, so the row then says nothing about
    them, while a reward it paid can still be taken back and still counts
    towards the referrer's limit.
    """

    id = models.BigAutoField(primary_key=True)
    friend = models.OneToOneField(
        "user.UserAccount",
        related_name="referral",
        null=True,
        on_delete=models.SET_NULL,
        verbose_name=_("Friend"),
        help_text=_("The customer who signed up with the code."),
    )
    referrer = models.ForeignKey(
        "user.UserAccount",
        related_name="referrals_made",
        null=True,
        on_delete=models.SET_NULL,
        db_index=False,
        verbose_name=_("Referrer"),
        help_text=_("The customer whose code it was."),
    )
    reward: ReferralReward

    class Meta(TypedModelMeta):
        verbose_name = _("Friend referral")
        verbose_name_plural = _("Friend referrals")
        ordering = ["-created_at"]
        db_table = "loyalty_referral"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(friend=models.F("referrer")),
                name="loyalty_referral_not_self",
            ),
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["referrer"], name="loyalty_ref_referrer_ix"),
        ]

    def __str__(self):
        return gettext("Friend referral #%(id)s") % {"id": self.pk}


class ReferralReward(TimeStampMixinModel, UUIDModel):
    """What a referral's first completed order led to: the points paid, or
    why they were not.

    One row per referral, by the ``referral`` column's unique constraint,
    written in the transaction that writes the points: that constraint is
    what makes the reward paid once, however many orders complete at the
    same moment.
    """

    id = models.BigAutoField(primary_key=True)
    referral = models.OneToOneField(
        Referral,
        related_name="reward",
        on_delete=models.CASCADE,
        verbose_name=_("Friend referral"),
    )
    order = models.ForeignKey(
        "order.Order",
        related_name="referral_rewards",
        null=True,
        on_delete=models.SET_NULL,
        db_index=False,
        verbose_name=_("Order"),
        help_text=_("The friend's first completed order."),
    )
    referrer_points = models.PositiveIntegerField(
        _("Referrer's points"), default=0
    )
    friend_points = models.PositiveIntegerField(_("Friend's points"), default=0)
    refusal = models.CharField(
        _("Why it was not paid"),
        max_length=20,
        choices=ReferralRefusal.choices,
        blank=True,
        default="",
        db_default="",
    )
    taken_back_at = models.DateTimeField(
        _("Taken back at"),
        null=True,
        blank=True,
        help_text=_(
            "When the points were taken back because the order was refunded "
            "in full."
        ),
    )
    referrer_points_taken_back = models.PositiveIntegerField(
        _("Taken back from the referrer"), default=0
    )
    friend_points_taken_back = models.PositiveIntegerField(
        _("Taken back from the friend"), default=0
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Referral reward")
        verbose_name_plural = _("Referral rewards")
        ordering = ["-created_at"]
        db_table = "loyalty_referral_reward"
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["order"], name="loyalty_refrew_order_ix"),
        ]

    def __str__(self):
        return gettext("Reward of friend referral #%(id)s") % {
            "id": self.referral_id
        }
