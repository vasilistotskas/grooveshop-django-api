from __future__ import annotations

from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from simple_history.models import HistoricalRecords

from core.models import TimeStampMixinModel, UUIDModel
from emails.registry import UnknownEmailType, registry, type_title
from emails.status import Status
from emails.types import KEY_MAX_LENGTH, SUBJECT_MAX_LENGTH
from tenant.staff_actors import (
    StaffActor,
    history_user_getter,
    history_user_setter,
)
lazy from user.models.account import UserAccount

#: The ``EmailOptOut.type_key`` that covers every marketing type.
EVERY_MARKETING_TYPE = "*"
#: The ``EmailOptOut.type_key`` that covers every marketing type sent without
#: the recipient's consent (``MarketingBasis.EXISTING_CUSTOMER``), the types
#: added later included. No email type can have it as its key.
MARKETING_WITHOUT_CONSENT = "*without_consent"
#: The ``EmailOptOut.type_key`` for an objection to being chosen for a
#: newsletter campaign by one's purchases (``newsletter.part``; GDPR art.
#: 21(2) and (3)). It stops no email type on its own; ``EVERY_MARKETING_TYPE``
#: and ``MARKETING_WITHOUT_CONSENT`` cover it too unless it is in their
#: ``except_types``.
NEWSLETTER_BY_PURCHASES = "*newsletter_by_purchases"
#: The label of ``NEWSLETTER_BY_PURCHASES`` in the customer's preferences, and
#: the one staff read, which speaks of somebody else's purchases.
NEWSLETTER_BY_PURCHASES_TITLE = _("Choosing newsletters by your purchases")
NEWSLETTER_BY_PURCHASES_STAFF_TITLE = _("Choosing newsletters by purchases")

EMAIL_TYPE_REQUIRED = "email_type_required"
UNKNOWN_EMAIL_TYPE = "unknown_email_type"


class EmailSwitch(TimeStampMixinModel):
    """An email type this store turned off.

    Sparse: a type with no row is on, so a new type needs no data
    migration and "on" is never stored. Written only through
    ``emails.services.set_switch``; a required type has no row, ever.
    """

    type_key = models.CharField(
        _("Email type"), max_length=KEY_MAX_LENGTH, unique=True
    )
    changed_by_staff_id = models.BigIntegerField(
        _("Changed by (staff)"),
        null=True,
        blank=True,
        help_text=_(
            "Id of the platform staff member who switched this type off "
            "(public schema, not a store user). Read it through "
            "``changed_by_staff``."
        ),
    )
    changed_by_staff = StaffActor()

    #: Who made the change, for the next history row (simple-history).
    _history_user: UserAccount

    history = HistoricalRecords(
        history_user_id_field=models.BigIntegerField(null=True),
        history_user_getter=history_user_getter,
        history_user_setter=history_user_setter,
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Email switch")
        verbose_name_plural = _("Email switches")
        ordering = ["type_key"]
        indexes = [*TimeStampMixinModel.Meta.indexes]

    def __str__(self) -> str:
        return self.type_key

    def clean(self) -> None:
        try:
            email_type = registry.get(self.type_key)
        except UnknownEmailType:
            raise ValidationError(
                {
                    "type_key": ValidationError(
                        _("This email type does not exist."),
                        code=UNKNOWN_EMAIL_TYPE,
                    )
                }
            ) from None
        if not email_type.switchable:
            raise ValidationError(
                {
                    "type_key": ValidationError(
                        _("This email is required and cannot be switched off."),
                        code=EMAIL_TYPE_REQUIRED,
                    )
                }
            )


class EmailOptOut(TimeStampMixinModel):
    """A recipient who does not want one marketing type, every marketing
    type, or every one they did not ask for.

    Keyed by a hash of the address (``emails.optout.address_hash``), so the
    table holds no address and survives the person's account.
    """

    class Source(models.TextChoices):
        LINK = "link", _("Unsubscribe link")
        ONE_CLICK = "one_click", _("One-click unsubscribe")
        ACCOUNT = "account", _("Account preferences")
        STAFF = "staff", _("Store staff")
        COMPLAINT = "complaint", _("Spam complaint")
        CHECKOUT = "checkout", _("Checkout")
        SIGNUP = "signup", _("Sign-up")

    address_hash = models.CharField(_("Address hash"), max_length=64)
    type_key = models.CharField(
        _("Email type"),
        max_length=KEY_MAX_LENGTH,
        help_text=_(
            "An email type, * for every marketing type, or "
            "*without_consent for every marketing type sent without the "
            "recipient's consent."
        ),
    )
    except_types = ArrayField(
        models.CharField(max_length=KEY_MAX_LENGTH),
        blank=True,
        default=list,
        db_default=[],
        verbose_name=_("Except"),
        help_text=_(
            "The email types the person turned back on, which this row no "
            "longer stops. Only a row for several types has any."
        ),
    )
    source = models.CharField(
        _("Source"), max_length=16, choices=Source.choices
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Email opt-out")
        verbose_name_plural = _("Email opt-outs")
        constraints = [
            models.UniqueConstraint(
                fields=["address_hash", "type_key"],
                name="emails_optout_unique_address_type",
            )
        ]
        indexes = [*TimeStampMixinModel.Meta.indexes]

    def __str__(self) -> str:
        return self.type_key

    @property
    def covers(self) -> str:
        """What the row stops, for staff to read."""
        if self.type_key == EVERY_MARKETING_TYPE:
            scope = str(_("Every marketing email"))
        elif self.type_key == MARKETING_WITHOUT_CONSENT:
            scope = str(_("Marketing emails the customer did not ask for"))
        elif self.type_key == NEWSLETTER_BY_PURCHASES:
            return str(NEWSLETTER_BY_PURCHASES_STAFF_TITLE)
        else:
            return type_title(self.type_key)
        if not self.except_types:
            return scope
        return _("%(scope)s, except: %(types)s") % {
            "scope": scope,
            "types": ", ".join(
                str(NEWSLETTER_BY_PURCHASES_STAFF_TITLE)
                if key == NEWSLETTER_BY_PURCHASES
                else type_title(key)
                for key in self.except_types
            ),
        }


class EmailProvider(models.TextChoices):
    """The transport that carried a message."""

    SMTP = "smtp", _("SMTP")
    RESEND = "resend", _("Resend")


class EmailLog(TimeStampMixinModel, UUIDModel):
    """One recipient's delivery of one email: sent, skipped or failed.

    Written by ``send_email`` (``emails.log``) in the schema the mail is
    sent under, so a store's rows are in its schema and a platform type's
    in ``public``. The row holds no address (a keyed hash and a masked form
    only) and no body: a body is re-rendered from the type and its object.
    The ``uuid`` is the idempotency key and the hidden tag the provider
    carries, which is how a provider event finds its row.
    """

    type_key = models.CharField(_("Email type"), max_length=KEY_MAX_LENGTH)
    status = models.CharField(
        _("Status"), max_length=24, choices=Status.choices
    )
    reason = models.CharField(
        _("Reason"),
        max_length=120,
        blank=True,
        help_text=_("The closed gate's label, for a skipped feature."),
    )
    recipient_hash = models.CharField(
        _("Recipient hash"),
        max_length=64,
        blank=True,
        help_text=_(
            "Keyed hash of the address; empty when the mail had no "
            "recipient to write to."
        ),
    )
    recipient_masked = models.CharField(
        _("Recipient"), max_length=120, blank=True
    )
    language = models.CharField(_("Language"), max_length=8, blank=True)
    subject = models.CharField(
        _("Subject"), max_length=SUBJECT_MAX_LENGTH, blank=True
    )
    provider = models.CharField(
        _("Provider"), max_length=16, choices=EmailProvider.choices, blank=True
    )
    provider_message_id = models.CharField(
        _("Provider message id"),
        max_length=64,
        null=True,
        blank=True,
        unique=True,
        help_text=_(
            "The id the provider returned. Empty over SMTP, which returns none."
        ),
    )
    error = models.TextField(
        _("Error"),
        blank=True,
        help_text=_("The failure's class and code; never the address."),
    )
    sent_at = models.DateTimeField(_("Sent at"), null=True, blank=True)
    last_event_at = models.DateTimeField(
        _("Last event at"), null=True, blank=True
    )
    is_test = models.BooleanField(
        _("Test send"),
        default=False,
        db_default=False,
        help_text=_("Sent from the admin's Send test, to the staff member."),
    )
    triggered_by_staff_id = models.BigIntegerField(
        _("Triggered by (staff)"),
        null=True,
        blank=True,
        help_text=_(
            "Id of the platform staff member who sent this test (public "
            "schema, not a store user). Read it through "
            "``triggered_by_staff``."
        ),
    )
    triggered_by_staff = StaffActor()
    events: RelatedManager[EmailEvent]

    class Meta(TypedModelMeta):
        verbose_name = _("Email log")
        verbose_name_plural = _("Email logs")
        ordering = ["-created_at"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            models.Index(
                fields=["type_key", "created_at"], name="emaillog_type_ix"
            ),
            models.Index(
                fields=["status", "created_at"], name="emaillog_status_ix"
            ),
            models.Index(fields=["recipient_hash"], name="emaillog_rcpt_ix"),
        ]

    def __str__(self) -> str:
        return f"{self.type_key} {self.status}"


class EmailEvent(models.Model):
    """One provider event on an :class:`EmailLog` row (the webhook's)."""

    log = models.ForeignKey(
        EmailLog,
        on_delete=models.CASCADE,
        related_name="events",
        verbose_name=_("Email log"),
    )
    provider_event_id = models.CharField(
        _("Provider event id"), max_length=128, unique=True
    )
    type = models.CharField(_("Event"), max_length=64)
    occurred_at = models.DateTimeField(_("Occurred at"))
    detail = models.JSONField(
        _("Detail"),
        default=dict,
        blank=True,
        help_text=_("The bounce type and sub-type; never an address."),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Email event")
        verbose_name_plural = _("Email events")
        ordering = ["occurred_at"]

    def __str__(self) -> str:
        return self.type


class EmailSuppression(TimeStampMixinModel):
    """A hold on an address that must not be written to again, by hash.

    Kept until removed: a protective record, holding only the hash and the
    masked form. ``scope`` says how much it blocks. An address can have
    several holds, each lifted on its own: one per provider team that
    suppressed it (``team``) and per scope. One no provider holds is
    ``Team.NONE`` (the mail server refused a store's test, from the next
    release), and one written before holds had teams has no team
    (unknown). The address is blocked while any hold whose scope covers the
    email is there (``emails.suppression.blocking``).
    """

    class Reason(models.TextChoices):
        HARD_BOUNCE = "hard_bounce", _("Hard bounce")
        COMPLAINT = "complaint", _("Spam complaint")
        PROVIDER = "provider", _("Suppressed by the provider")

    class Scope(models.TextChoices):
        ALL = "all", _("All email")
        MARKETING = "marketing", _("Marketing email")

    class Team(models.TextChoices):
        PLATFORM = "platform", _("The platform's")
        OWN = "own", _("The store's own")
        #: The platform's alone: the mail server refused a store's test of the
        #: address for good (``emails.inbox_check``), and no provider holds it.
        NONE = "none", _("No provider")

    address_hash = models.CharField(_("Address hash"), max_length=64)
    recipient_masked = models.CharField(_("Address"), max_length=120)
    reason = models.CharField(
        _("Reason"), max_length=16, choices=Reason.choices
    )
    scope = models.CharField(_("Scope"), max_length=16, choices=Scope.choices)
    source_log = models.ForeignKey(
        EmailLog,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("Source log"),
    )
    team = models.CharField(
        _("Held by"),
        max_length=16,
        choices=Team.choices,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The email provider's team whose suppression list holds the "
            "address, from the endpoint that reported it. No provider: a hold "
            "of the platform's alone, written when the mail server refused a "
            "store's test, which only a deletion here lifts. Empty: the team "
            "is unknown, a hold written before holds had teams. A removal at "
            "the provider by either team lifts it, and the next event about "
            "the address of its scope gives it that event's team."
        ),
    )
    held_since = models.DateTimeField(
        _("Suppressed since"),
        null=True,
        blank=True,
        help_text=_(
            "When the team's latest event of this scope suppressed the "
            "address, by the provider's clock. A removal by the same team "
            "lifts the hold only when it happened later."
        ),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Email suppression")
        verbose_name_plural = _("Email suppressions")
        indexes = [*TimeStampMixinModel.Meta.indexes]
        constraints = [
            models.UniqueConstraint(
                fields=["address_hash", "team", "scope"],
                name="email_suppression_one_hold_per_team_scope",
            )
        ]

    def __str__(self) -> str:
        return self.recipient_masked


class EmailSuppressionRemoval(models.Model):
    """When a provider team last removed an address from its suppression
    list, by hash: a suppression event older than this is about a hold
    already gone, and must not suppress the address again.

    The platform's team keeps one list for ``public`` and every store it
    sends for, so its rows are in ``public``; a store's own team's are in
    that store's schema. Written by ``emails.suppression.record_removal``.
    """

    address_hash = models.CharField(_("Address hash"), max_length=64)
    #: A provider team's removal: never ``Team.NONE``, which no provider
    #: holds.
    team = models.CharField(
        _("Team"),
        max_length=16,
        choices=[
            (team.value, team.label)
            for team in (
                EmailSuppression.Team.PLATFORM,
                EmailSuppression.Team.OWN,
            )
        ],
    )
    removed_at = models.DateTimeField(_("Removed at"))

    class Meta(TypedModelMeta):
        verbose_name = _("Email suppression removal")
        verbose_name_plural = _("Email suppression removals")
        constraints = [
            models.UniqueConstraint(
                fields=["address_hash", "team"],
                name="email_suppression_removal_once_per_team",
            )
        ]

    def __str__(self) -> str:
        return f"{self.team}: {self.removed_at:%Y-%m-%d %H:%M}"


class EmailInboxNotice(models.Model):
    """When an owner of the store was last told that one of its inboxes is
    suppressed (``emails.tasks.tell_owners_inbox_suppressed``), by hash: one
    row per inbox and owner, so each owner is told at most once per
    ``EMAIL_INBOX_NOTICE_INTERVAL_HOURS``, however many tasks run and
    whichever holds come and go."""

    address_hash = models.CharField(_("Inbox hash"), max_length=64)
    recipient_hash = models.CharField(_("Owner address hash"), max_length=64)
    notified_at = models.DateTimeField(_("Told at"))

    class Meta(TypedModelMeta):
        verbose_name = _("Inbox notice")
        verbose_name_plural = _("Inbox notices")
        constraints = [
            models.UniqueConstraint(
                fields=["address_hash", "recipient_hash"],
                name="email_inbox_notice_once_per_owner",
            )
        ]

    def __str__(self) -> str:
        return f"{self.notified_at:%Y-%m-%d %H:%M}"
