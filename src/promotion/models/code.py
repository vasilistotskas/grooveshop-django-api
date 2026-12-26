from django.contrib.postgres.indexes import BTreeIndex
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel
from promotion.managers.code import PromotionCodeManager


def end_with_account(collector, field, sub_objs, using):
    """``on_delete`` of ``PromotionCode.assigned_to``: a personal code ends
    with its account, however the account is deleted.

    The delete that takes the owner away (``is_personal``) switches the code
    off and marks it (``owner_deleted``) in the same transaction. The row
    stays: redemptions name it.
    """
    # The owner last: emptying the column the updates are filtered by.
    for name, value in (("is_active", False), ("owner_deleted", True)):
        collector.add_field_update(
            field.model._meta.get_field(name), value, sub_objs
        )
    collector.add_field_update(field, None, sub_objs)


# Like Django's ``SET_NULL``: the collector hands over an unevaluated
# queryset and the updates run in the database.
vars(end_with_account).update(lazy_sub_objs=True)


class PromotionCode(TimeStampMixinModel):
    id = models.BigAutoField(primary_key=True)
    promotion = models.ForeignKey(
        "promotion.Promotion",
        related_name="codes",
        on_delete=models.CASCADE,
        verbose_name=_("Promotion"),
    )
    code = models.CharField(
        _("Code"),
        max_length=40,
        unique=True,
        help_text=_("Case-insensitive; stored uppercase"),
    )
    usage_limit = models.PositiveIntegerField(
        _("Usage Limit"),
        null=True,
        blank=True,
        help_text=_(
            "Maximum number of orders that may use this specific code "
            "(1 for single-use bulk codes); empty means unlimited"
        ),
    )
    assigned_to = models.ForeignKey(
        "user.UserAccount",
        related_name="assigned_promotion_codes",
        null=True,
        blank=True,
        on_delete=end_with_account,
        help_text=_(
            "When set, only this customer can redeem the code (personal coupon)"
        ),
        verbose_name=_("Assigned To"),
    )
    assigned_to_email = models.EmailField(
        _("Assigned To Email"),
        blank=True,
        default="",
        help_text=_(
            "When set, only checkouts with this email can redeem the "
            "code — covers guests without an account"
        ),
    )
    is_active = models.BooleanField(_("Active"), default=True)
    owner_deleted = models.BooleanField(
        _("Owner account deleted"),
        default=False,
        db_default=False,
        editable=False,
        help_text=_(
            "The customer this code was assigned to deleted their account. "
            "Assign it again before you switch it on."
        ),
    )

    objects: PromotionCodeManager = PromotionCodeManager()
    #: Set for one save or delete (``promotion.signals``): the promotion the
    #: code was shown for before it.
    _was_published_in: int | None

    class Meta(TypedModelMeta):
        verbose_name = _("Promotion Code")
        verbose_name_plural = _("Promotion Codes")
        ordering = ["-created_at"]
        db_table = "promotion_code"
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["promotion"], name="promotion_code_promo_ix"),
        ]

    def __str__(self):
        return self.code

    @property
    def is_personal(self) -> bool:
        """Whether the code is reserved for one customer (id or email)."""
        return self.assigned_to_id is not None or bool(self.assigned_to_email)

    def clean(self):
        super().clean()
        if self.is_active and self.owner_deleted and not self.is_personal:
            raise ValidationError(
                {
                    "is_active": ValidationError(
                        _(
                            "The customer this code was assigned to deleted "
                            "their account. Assign it again before you switch "
                            "it on."
                        ),
                        code="owner_deleted",
                    )
                }
            )

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)
