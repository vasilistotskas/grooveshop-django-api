from datetime import timedelta

from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from parler.models import TranslatedFields

from core.models import TimeStampMixinModel, TranslatableModel, UUIDModel
from core.utils.tenant_urls import validate_storefront_path
from notification.enum import (
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationPriorityEnum,
    NotificationTypeEnum,
)
from notification.managers import NotificationManager

EXPIRATION_DAYS = 6 * 30


class Notification(TranslatableModel, TimeStampMixinModel, UUIDModel):
    # A locale-neutral storefront path (``/account/orders/42``), never an
    # absolute URL: the storefront opens it in the viewer's current
    # locale. ``max_length`` is the 200 the URLField carried.
    link = models.CharField(
        _("Link"),
        max_length=200,
        blank=True,
        default="",
        validators=[validate_storefront_path],
        help_text=_(
            "Storefront path, e.g. /account/orders/42. No host and no "
            "language prefix: it opens in the reader's language."
        ),
    )
    kind = models.CharField(
        _("Kind"),
        max_length=250,
        choices=NotificationKindEnum.choices,
        default=NotificationKindEnum.INFO,
    )
    category = models.CharField(
        _("Category"),
        max_length=50,
        choices=NotificationCategoryEnum.choices,
        default=NotificationCategoryEnum.SYSTEM,
    )
    priority = models.CharField(
        _("Priority"),
        max_length=20,
        choices=NotificationPriorityEnum.choices,
        default=NotificationPriorityEnum.NORMAL,
    )
    notification_type = models.CharField(
        _("Notification Type"),
        max_length=100,
        blank=True,
        choices=NotificationTypeEnum.choices,
        help_text=_(
            "Fine-grained event identifier. See "
            "``notification.enum.NotificationTypeEnum`` for the full "
            "catalogue. Left blank for ad-hoc admin broadcasts."
        ),
    )
    expiry_date = models.DateTimeField(
        _("Expiry Date"),
        null=True,
        blank=True,
        db_default=Now() + timedelta(days=EXPIRATION_DAYS),
    )
    # The dispatch that wrote this notification, for the user it is for
    # (``notification.services.create_user_notification``): every copy of a
    # task carries the same key, so the second copy finds the row instead of
    # writing another. Empty for a notification written outside a task.
    dispatch_key = models.UUIDField(
        _("Dispatch key"), null=True, blank=True, editable=False
    )
    #: The texts in the current language, translated fields.
    title: str
    message: str

    translations = TranslatedFields(
        title=models.CharField(_("Title"), max_length=250),
        message=models.TextField(_("Message")),
    )

    objects: NotificationManager = NotificationManager()

    def __str__(self):
        title = self.safe_translation_getter("title", any_language=True)
        snippet = f"{title[:50]}..." if title else gettext("Untitled")
        return f"{self.get_kind_display()}: {snippet}"

    class Meta(TypedModelMeta):
        verbose_name = _("Notification")
        verbose_name_plural = _("Notifications")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["dispatch_key"],
                condition=models.Q(dispatch_key__isnull=False),
                name="notification_dispatch_key_unique",
            ),
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["kind"], name="notification_kind_ix"),
            BTreeIndex(fields=["category"], name="notification_category_ix"),
            BTreeIndex(fields=["priority"], name="notification_priority_ix"),
            BTreeIndex(
                fields=["notification_type"], name="notification_type_ix"
            ),
            BTreeIndex(
                fields=["expiry_date"], name="notification_expiry_date_ix"
            ),
            BTreeIndex(
                fields=["category", "priority"], name="notification_cat_pri_ix"
            ),
        ]

    def is_expired(self):
        return self.expiry_date and timezone.now() > self.expiry_date
