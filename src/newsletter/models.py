"""A campaign: what a store writes to the subscribers of one topic, in each
language, with the products it shows (``newsletter.mail`` renders it), and
whom it was sent to (``newsletter.sending``, ``newsletter.batches``)."""

from __future__ import annotations

from typing import Any

from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from parler.models import TranslatableModel, TranslatedFields
from simple_history.models import HistoricalRecords

from core.fields.rich_text import RichTextField
from core.fields.url import WebURLField
from core.models import SortableModel, TimeStampMixinModel, UUIDModel
from emails.types import SUBJECT_MAX_LENGTH
from newsletter.part import validate_part
from newsletter.validators import validate_campaign_body
from tenant.staff_actors import (
    StaffActor,
    history_user_getter,
    history_user_setter,
)
from user.models.subscription import SubscriptionTopic, UserSubscription

#: The products one campaign can show (the admin's limit: counted over the
#: whole submitted list, so one can be swapped for another in one save).
MAX_PRODUCTS = 12


class PauseReason(models.TextChoices):
    """Why a campaign stopped before its end. Only **Continue** starts it
    again, whatever stopped it."""

    STAFF = "STAFF", _("Paused by your team")
    STORE_SUSPENDED = "STORE_SUSPENDED", _("The store is suspended")
    SWITCHED_OFF = (
        "SWITCHED_OFF",
        _("The newsletter, or its email, is switched off"),
    )
    NO_DOMAIN = "NO_DOMAIN", _("The store has no sending domain of its own")
    LEGAL_DETAILS = (
        "LEGAL_DETAILS",
        _("The store's legal details are incomplete"),
    )
    TOPIC_CLOSED = "TOPIC_CLOSED", _("Its topic no longer takes campaigns")
    SENDER_REFUSED = (
        "SENDER_REFUSED",
        _("The email provider refused the store's sending setup"),
    )
    MONTHLY_QUOTA = (
        "MONTHLY_QUOTA",
        _("The month's emails are used up at the email provider"),
    )
    CANNOT_BUILD = "CANNOT_BUILD", _("The message cannot be built")
    REFUSED = "REFUSED", _("The email provider refused too many messages")
    BOUNCES = "BOUNCES", _("Too many addresses do not exist")
    COMPLAINTS = "COMPLAINTS", _("Too many people marked it as spam")


class NotStartedReason(models.TextChoices):
    """Why a scheduled campaign went back to draft at its time."""

    INCOMPLETE = "INCOMPLETE", _("Something it needs is missing")
    STORE_SUSPENDED = "STORE_SUSPENDED", _("The store is suspended")
    SWITCHED_OFF = (
        "SWITCHED_OFF",
        _("The newsletter, or its email, is switched off"),
    )
    TOPIC_CLOSED = "TOPIC_CLOSED", _("Its topic no longer takes campaigns")
    NO_READERS = "NO_READERS", _("The topic has no subscribers who may get it")
    ANOTHER_SENDING = (
        "ANOTHER_SENDING",
        _("Another campaign was still being sent"),
    )
    MISSED = "MISSED", _("Its time passed while our system was down")


class NewsletterCampaign(TranslatableModel, TimeStampMixinModel, UUIDModel):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", _("Draft")
        SCHEDULED = "SCHEDULED", _("Scheduled")
        SENDING = "SENDING", _("Sending")
        PAUSED = "PAUSED", _("Paused")
        SENT = "SENT", _("Sent")
        CANCELLED = "CANCELLED", _("Cancelled")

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
        help_text=_("Its subscribers receive the campaign."),
    )
    #: Which of the topic's subscribers it is for (``newsletter.part``).
    part = models.JSONField(
        _("Who gets it"),
        default=dict,
        db_default={},
        blank=True,
        validators=[validate_part],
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
    sent_by_id = models.BigIntegerField(_("Sent by"), null=True, blank=True)
    sent_by = StaffActor()
    #: When it starts by itself; on a draft, when it was to start and did not
    #: (``not_started_reason``).
    scheduled_for = models.DateTimeField(
        _("Scheduled for"), null=True, blank=True
    )
    not_started_reason = models.CharField(
        _("Why it did not start"),
        max_length=20,
        choices=NotStartedReason.choices,
        blank=True,
        default="",
        db_default="",
    )
    started_at = models.DateTimeField(_("Started at"), null=True, blank=True)
    finished_at = models.DateTimeField(_("Finished at"), null=True, blank=True)
    pause_reason = models.CharField(
        _("Why it is paused"),
        max_length=20,
        choices=PauseReason.choices,
        blank=True,
        default="",
        db_default="",
    )
    #: Which run of the sender is next: a copy of an earlier one (a message
    #: delivered twice, the sweep's) finds another number and does nothing.
    step = models.PositiveIntegerField(
        _("Step"), default=0, db_default=0, editable=False
    )
    next_batch_at = models.DateTimeField(
        _("Next batch at"), null=True, blank=True, editable=False
    )
    #: Whether its mails say if they arrived and who left through them: not
    #: those of a campaign started before we recorded it.
    counts_results = models.BooleanField(
        _("Counts deliveries and unsubscribes"),
        default=False,
        db_default=False,
        editable=False,
    )
    #: How many recipients ended in each way, written before their rows are
    #: deleted (``newsletter.tasks``).
    totals = models.JSONField(
        _("Totals"), default=dict, db_default={}, blank=True, editable=False
    )
    campaign_products: RelatedManager[CampaignProduct]
    recipients: RelatedManager[CampaignRecipient]
    #: The texts in the current language, translated fields.
    subject: str
    preheader: str
    body: str
    button_label: str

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
        # The sender's own bookkeeping, not something a person changed.
        excluded_fields=[
            "step",
            "next_batch_at",
            "counts_results",
            "totals",
        ],
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Campaign")
        verbose_name_plural = _("Campaigns")
        ordering = ["-created_at"]
        indexes = [*TimeStampMixinModel.Meta.indexes]
        permissions = [("send_campaign", "Can send a campaign")]
        constraints = [
            # One campaign at a time per store (each store has its schema).
            models.UniqueConstraint(
                fields=["status"],
                condition=models.Q(status="SENDING"),
                name="newsletter_one_campaign_sending",
            )
        ]

    def __str__(self) -> str:
        return self.name or gettext("Unnamed campaign")

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Whatever writes it: nobody outside the conditions that can be read
        # back may get the campaign.
        validate_part(self.part)
        super().save(*args, **kwargs)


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


class CampaignRecipient(TimeStampMixinModel, UUIDModel):
    """One mailbox a campaign goes to, and what became of it.

    Written once, when somebody presses Send. It holds no address, only its
    keyed hash (``emails.optout.address_hash``); the address is read from the
    subscription when its batch is sent. ``uuid`` is also the uuid of the
    ``EmailLog`` row of its mail, so a provider's event finds it.

    A PENDING row with a ``batch`` is in the batch being sent, and one with
    an ``attempted_at`` was in a request whose answer is not known. That is the
    time of the last request, the day the mail counts on
    (``newsletter.daily``); ``first_attempt_at`` is the first one's, which its
    idempotency key dates from.
    """

    class Status(models.TextChoices):
        PENDING = "PENDING", _("Waiting")
        SENT = "SENT", _("Sent")
        SKIPPED = "SKIPPED", _("Skipped")
        FAILED = "FAILED", _("Failed")
        UNKNOWN = "UNKNOWN", _("Outcome unknown")
        BOUNCED = "BOUNCED", _("Bounced")
        COMPLAINED = "COMPLAINED", _("Marked as spam")

    class SkipReason(models.TextChoices):
        NOT_SUBSCRIBED = "NOT_SUBSCRIBED", _("No longer a subscriber")
        OPTED_OUT = "OPTED_OUT", _("Opted out of marketing emails")
        SUPPRESSED = "SUPPRESSED", _("Address suppressed")
        DUPLICATE = "DUPLICATE", _("The mailbox is in the campaign already")
        CANCELLED = "CANCELLED", _("The campaign was cancelled")

    campaign = models.ForeignKey(
        NewsletterCampaign,
        on_delete=models.CASCADE,
        related_name="recipients",
        verbose_name=_("Campaign"),
    )
    subscription = models.ForeignKey(
        UserSubscription,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name=_("Subscription"),
        null=True,
        blank=True,
    )
    address_hash = models.CharField(_("Address hash"), max_length=64)
    language = models.CharField(_("Language"), max_length=10)
    status = models.CharField(
        _("Status"),
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_default=Status.PENDING,
    )
    skip_reason = models.CharField(
        _("Why it was skipped"),
        max_length=16,
        choices=SkipReason.choices,
        blank=True,
        default="",
        db_default="",
    )
    batch = models.PositiveIntegerField(_("Batch"), null=True, blank=True)
    attempted_at = models.DateTimeField(
        _("Attempted at"), null=True, blank=True
    )
    first_attempt_at = models.DateTimeField(
        _("First attempted at"), null=True, blank=True
    )
    #: The provider's word that the mailbox's own server took the mail.
    delivered_at = models.DateTimeField(
        _("Delivered at"), null=True, blank=True
    )
    #: When this mail's own unsubscribe link, or its one-click header, was
    #: used.
    unsubscribed_at = models.DateTimeField(
        _("Unsubscribed at"), null=True, blank=True
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Campaign recipient")
        verbose_name_plural = _("Campaign recipients")
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "address_hash"],
                name="campaign_recipient_once",
            )
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            models.Index(
                fields=["campaign", "status", "batch"],
                name="campaign_rcpt_status_ix",
            ),
            models.Index(
                fields=["attempted_at"], name="campaign_rcpt_attempt_ix"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.campaign_id}: {self.status}"
