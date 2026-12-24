"""A campaign: what a store writes to the subscribers of one topic, in each
language, with the products it shows. ``newsletter.mail`` renders it."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from parler.models import TranslatableModel, TranslatedFields
from simple_history.models import HistoricalRecords

from core.fields.rich_text import RichTextField
from core.fields.url import WebURLField
from core.models import SortableModel, TimeStampMixinModel, UUIDModel
from emails.types import SUBJECT_MAX_LENGTH
from newsletter.validators import validate_campaign_body
from tenant.staff_actors import (
    StaffActor,
    history_user_getter,
    history_user_setter,
)
from user.models.subscription import SubscriptionTopic

#: The products one campaign can show.
MAX_PRODUCTS = 12


class NewsletterCampaign(TranslatableModel, TimeStampMixinModel, UUIDModel):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", _("Draft")

    name = models.CharField(
        _("Name"),
        max_length=100,
        default="",
        db_default="",
        help_text=_("Only your team sees it."),
    )
    topic = models.ForeignKey(
        SubscriptionTopic,
        on_delete=models.PROTECT,
        related_name="campaigns",
        verbose_name=_("Topic"),
        limit_choices_to=models.Q(
            is_active=True,
            category__in=sorted(SubscriptionTopic.CAMPAIGN_CATEGORIES),
        ),
        help_text=_("Its confirmed subscribers receive the campaign."),
    )
    status = models.CharField(
        _("Status"),
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT,
        db_default=Status.DRAFT,
    )
    button_url = WebURLField(
        _("Button link"), blank=True, default="", db_default=""
    )
    created_by_id = models.BigIntegerField(
        _("Created By"), null=True, blank=True
    )
    created_by = StaffActor()
    translations = TranslatedFields(
        subject=models.CharField(
            _("Subject"),
            max_length=SUBJECT_MAX_LENGTH,
            default="",
            db_default="",
        ),
        preheader=models.CharField(
            _("Preview text"),
            max_length=SUBJECT_MAX_LENGTH,
            blank=True,
            default="",
            db_default="",
            help_text=_("The line a mail program shows after the subject."),
        ),
        body=RichTextField(
            _("Body"),
            default="",
            db_default="",
            validators=[validate_campaign_body],
        ),
        button_label=models.CharField(
            _("Button text"),
            max_length=80,
            blank=True,
            default="",
            db_default="",
        ),
    )
    history = HistoricalRecords(
        history_user_id_field=models.BigIntegerField(null=True),
        history_user_getter=history_user_getter,
        history_user_setter=history_user_setter,
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Campaign")
        verbose_name_plural = _("Campaigns")
        ordering = ["-created_at"]
        indexes = [*TimeStampMixinModel.Meta.indexes]
        permissions = [("send_campaign", "Can send a campaign")]

    def __str__(self) -> str:
        return self.name or gettext("Unnamed campaign")


class CampaignProduct(SortableModel):
    """A product a campaign shows, in the order given."""

    campaign = models.ForeignKey(
        NewsletterCampaign,
        on_delete=models.CASCADE,
        related_name="campaign_products",
        verbose_name=_("Campaign"),
    )
    product = models.ForeignKey(
        "product.Product",
        on_delete=models.CASCADE,
        related_name="+",
        verbose_name=_("Product"),
    )

    class Meta(SortableModel.Meta, TypedModelMeta):
        verbose_name = _("Campaign product")
        verbose_name_plural = _("Campaign products")
        ordering = ["sort_order", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "product"],
                name="campaign_product_once",
            )
        ]

    def get_ordering_queryset(self) -> models.QuerySet[CampaignProduct]:
        return CampaignProduct.objects.filter(campaign_id=self.campaign_id)

    def clean(self) -> None:
        super().clean()
        others = self.get_ordering_queryset().exclude(pk=self.pk)
        if self.campaign_id and others.count() >= MAX_PRODUCTS:
            raise ValidationError(
                _("A campaign shows at most %(count)d products."),
                code="campaign_products_max",
                params={"count": MAX_PRODUCTS},
            )
